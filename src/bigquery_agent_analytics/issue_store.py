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

The issue tables hold only failures. ``record_checked_sessions`` appends one
row per session that was checked, the clean ones included, to
``agent_session_checks`` (#1004). The view ``agent_checked_sessions`` shows
each session once, with the result of the check that saw the most of it.

``rank_issues_by_outcome`` joins the issues to a table of the caller's own
business results, such as lost orders, and only reads (#1009).

``set_issue_status`` and ``record_fix`` append what people decided about an
issue, and the change that fixed it, to ``agent_issue_events`` (#1003). The
summary view shows each issue's current status, and ``list_issues`` leaves out
the issues marked ``not_an_issue`` unless asked.

``check_issue`` compares the checked sessions before and after a fix was
deployed, and says whether the issue is still happening, has stopped, or that
there is not enough data to tell (#1006). It only reads.

``update_issue_from_check`` closes an issue that such a check found to have
stopped, and reopens the same issue if it fails again (#1010). It writes
nothing unless asked.

``issues_after_fix`` compares each issue's share of the checked sessions
before and after the deployment of a fix, and only reads (#1007).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import dataclasses
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from fractions import Fraction
import hashlib
from importlib import metadata
import json
import logging
import math
import re
from typing import Any, Optional
from urllib.parse import urlsplit

from google.api_core import exceptions as gcp_exceptions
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
from .failure_judge import STATUS_EXCLUDED
from .failure_judge import STATUS_LABELED
from .failure_judge import STATUS_UNKNOWN
from .feedback import _validate_dataset_id
from .feedback import _validate_project_id
from .feedback import _validate_table_name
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
CHECKS_TABLE = "agent_session_checks"
CHECKED_SESSIONS_VIEW = "agent_checked_sessions"
EVENTS_TABLE = "agent_issue_events"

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

# What a check found. Only the caller can say that a session passed.
RESULT_PASSED = "passed"
RESULT_FAILED_CLEAR = "failed_clear"
RESULT_FAILED_UNCLEAR = "failed_unclear"
RESULT_EXCLUDED = "excluded"
RESULT_NOT_FINISHED = "not_finished"

EVENT_STATUS = "status"
EVENT_FIX = "fix"

ISSUE_OPEN = "open"
ISSUE_IN_PROGRESS = "in_progress"
ISSUE_RESOLVED = "resolved"
ISSUE_NOT_AN_ISSUE = "not_an_issue"
_ISSUE_STATUSES = (
    ISSUE_OPEN,
    ISSUE_IN_PROGRESS,
    ISSUE_RESOLVED,
    ISSUE_NOT_AN_ISSUE,
)

# Who decided that an issue is resolved.
DECIDED_BY_PERSON = "person"
DECIDED_BY_PRODUCTION_CHECK = "production_check"
_DECIDERS = (DECIDED_BY_PERSON, DECIDED_BY_PRODUCTION_CHECK)

# What ``check_issue`` answers.
ANSWER_STILL_HAPPENING = "still_happening"
ANSWER_NOT_ENOUGH_DATA = "not_enough_data"
ANSWER_STOPPED = "stopped"

# Why there is not enough data.
NO_BASELINE = "no_baseline"
TOO_FEW_SESSIONS = "too_few_sessions"
CHECKS_NOT_FINISHED = "checks_not_finished"
DIAGNOSES_NOT_RECORDED = "diagnoses_not_recorded"
CHECKS_CHANGED = "checks_changed"

# What ``update_issue_from_check`` does, or would do.
ACTION_CLOSE = "close"
ACTION_REOPEN = "reopen"
ACTION_NONE = "none"

# Why it does nothing.
MARKED_NOT_AN_ISSUE = "not_an_issue"
NOT_STOPPED = "not_stopped"
CLOSED_BEFORE = "closed_before"
NO_NEW_FAILURE = "no_new_failure"

# Enough sessions means that, at the earlier rate, so many in a row without
# the issue have a chance below this one. A frequent issue still needs
# ``_MIN_SESSIONS``.
_CHANCE = 0.05
_MIN_SESSIONS = 20

MARK_NOT_ENOUGH_DATA = "not_enough_data"
MARK_NEW = "new"
MARK_WORSE = "worse"
MARK_NOT_WORSE = "not_worse"

_MATCH_RESULTS = {
    MATCH_MATCHABLE: RESULT_FAILED_CLEAR,
    MATCH_WAITING: RESULT_FAILED_UNCLEAR,
    MATCH_EXCLUDED: RESULT_EXCLUDED,
}
# With any other status, or without a judge, the check did not finish.
_FINISHED_STATUSES = frozenset(
    {STATUS_LABELED, STATUS_UNKNOWN, STATUS_EXCLUDED}
)


def _read_sdk_version() -> Optional[str]:
  """The release as it is named, not in the form a job label needs."""
  try:
    return metadata.version("bigquery-agent-analytics")
  except metadata.PackageNotFoundError:
    return None


_SDK_VERSION = _read_sdk_version()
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
  session_time TIMESTAMP,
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

# A status event has ``decided_at`` and a fix has ``deployed_at``. The columns
# of the other kind are null, but for the ``deployment`` of a status event that
# ``update_issue_from_check`` wrote: the fix that it checked.
_EVENTS_DDL = """\
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.agent_issue_events` (
  event_id STRING,
  issue_id STRING,
  event_type STRING,
  status STRING,
  reason STRING,
  decided_by STRING,
  person_name STRING,
  decided_at TIMESTAMP,
  change_url STRING,
  deployment STRING,
  deployed_at TIMESTAMP,
  agent_version STRING,
  created_at TIMESTAMP
)
"""

# A session's diagnosis is the one that saw the most of it and, of those, the
# newest: if two batches overlap, the one that saw less can finish last. A row
# from before ``session_time`` was stored saw at least its failure. The one is
# picked over all its rows, before the matchable ones are kept: a session
# diagnosed again as waiting or excluded leaves the issue. Two writers can both
# insert a new issue, so only one row per issue ID is kept too.
#
# A dataset with the default collation ``und:ci`` gives it to these tables, and
# a comparison ignores case when either side does. Issue IDs are made with
# regard to case, so the collation is cleared here, for every use below.
_RANKED_CTES = """\
WITH ranked_evidence AS (
  SELECT
    COLLATE(identity_key, '') AS identity_key,
    COLLATE(session_id, '') AS session_id,
    COLLATE(user_id, '') AS user_id,
    COLLATE(match_status, '') AS match_status,
    COLLATE(root_agent_name, '') AS root_agent_name,
    COLLATE(failure_category, '') AS failure_category,
    COLLATE(rule_id, '') AS rule_id,
    COLLATE(tool_status, '') AS tool_status,
    COLLATE(tool, '') AS tool,
    COLLATE(judge_id, '') AS judge_id,
    COLLATE(taxonomy_version, '') AS taxonomy_version,
    session_time,
    failure_time,
    diagnosed_at,
    ROW_NUMBER() OVER (
      PARTITION BY COLLATE(identity_key, '')
      ORDER BY COALESCE(session_time, failure_time) DESC, diagnosed_at DESC,
        created_at DESC,
        COLLATE(evidence_id, '') DESC
    ) AS evidence_rank
  FROM `{project}.{dataset}.agent_issue_evidence`
),
ranked_issues AS (
  SELECT
    COLLATE(issue_id, '') AS issue_id,
    COLLATE(root_agent_name, '') AS root_agent_name,
    COLLATE(failure_category, '') AS failure_category,
    COLLATE(rule_id, '') AS rule_id,
    COLLATE(tool_status, '') AS tool_status,
    COLLATE(tool, '') AS tool,
    COLLATE(title, '') AS title,
    COLLATE(definition, '') AS definition,
    created_at,
    ROW_NUMBER() OVER (
      PARTITION BY COLLATE(issue_id, '')
      ORDER BY created_at, COLLATE(title, ''), COLLATE(definition, '')
    ) AS issue_rank
  FROM `{project}.{dataset}.agent_issues`
)"""

_EVIDENCE_OF_ISSUE = """\
  ON evidence.evidence_rank = 1
  AND evidence.match_status = 'matchable'
  AND evidence.root_agent_name = issues.root_agent_name
  AND evidence.failure_category = issues.failure_category
  AND evidence.rule_id = issues.rule_id
  AND evidence.tool_status = issues.tool_status
  AND COALESCE(evidence.tool, '') = COALESCE(issues.tool, '')"""

# One row per issue, so that its events can't multiply its sessions. On equal
# times the status that comes first in this list counts: a tie never hides an
# issue, and nothing depends on which row was stored first or stored twice.
_RANKED_STATUSES_CTE = """\
ranked_statuses AS (
  SELECT
    COLLATE(event_id, '') AS event_id,
    COLLATE(issue_id, '') AS issue_id,
    COLLATE(status, '') AS status,
    COLLATE(decided_by, '') AS decided_by,
    COLLATE(deployment, '') AS deployment,
    decided_at,
    ROW_NUMBER() OVER (
      PARTITION BY COLLATE(issue_id, '')
      ORDER BY
        decided_at DESC,
        CASE COLLATE(status, '')
          WHEN 'open' THEN 1
          WHEN 'in_progress' THEN 2
          WHEN 'resolved' THEN 3
          ELSE 4
        END,
        COLLATE(event_id, '')
    ) AS status_rank
  FROM `{project}.{dataset}.agent_issue_events`
  WHERE COLLATE(event_type, '') = 'status'
)"""

# An issue was reopened as often as its status changed from ``resolved`` to
# ``open`` or ``in_progress``. That is a change between two events in a row, so
# an event that two writers both stored still counts once.
_REOPENINGS_CTE = """\
reopenings AS (
  SELECT later.issue_id, COUNT(*) AS reopened_count
  FROM ranked_statuses AS later
  INNER JOIN ranked_statuses AS earlier
    ON earlier.issue_id = later.issue_id
    AND earlier.status_rank = later.status_rank + 1
  WHERE earlier.status = 'resolved'
    AND later.status IN ('open', 'in_progress')
  GROUP BY later.issue_id
)"""

_SUMMARY_SELECT = f"""\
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
  COUNT(evidence.identity_key) AS session_count,
  COALESCE(statuses.status, 'open') AS status,
  CASE WHEN statuses.status = 'resolved' THEN statuses.decided_by END
    AS resolved_by,
  COALESCE(reopenings.reopened_count, 0) AS reopened_count
FROM ranked_issues AS issues
LEFT JOIN ranked_evidence AS evidence
{_EVIDENCE_OF_ISSUE}
LEFT JOIN ranked_statuses AS statuses
  ON statuses.issue_id = issues.issue_id
  AND statuses.status_rank = 1
LEFT JOIN reopenings
  ON reopenings.issue_id = issues.issue_id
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
  issues.created_at,
  statuses.status,
  statuses.decided_by,
  reopenings.reopened_count
"""

_SUMMARY_VIEW_SQL = f"""\
CREATE VIEW IF NOT EXISTS `{{project}}.{{dataset}}.agent_issues_summary` AS
{_RANKED_CTES},
{_RANKED_STATUSES_CTE},
{_REOPENINGS_CTE}
{_SUMMARY_SELECT}"""

# Two writers can both store a fix under one deployment name, so only the first
# is kept, whichever change it links to.
_RANKED_FIXES_CTE = """\
ranked_fixes AS (
  SELECT
    COLLATE(issue_id, '') AS issue_id,
    COLLATE(change_url, '') AS change_url,
    COLLATE(deployment, '') AS deployment,
    deployed_at,
    COLLATE(agent_version, '') AS agent_version,
    ROW_NUMBER() OVER (
      PARTITION BY COLLATE(issue_id, ''), COLLATE(deployment, '')
      ORDER BY created_at, COLLATE(event_id, '')
    ) AS fix_rank
  FROM `{project}.{dataset}.agent_issue_events`
  WHERE COLLATE(event_type, '') = 'fix'
)"""

# These stand in for the statuses and the fixes when there is no events table.
# Their issue ID is null, which matches no issue, so each issue is open and has
# no fix. The types are those of the table.
_NO_EVENTS_CTES = """\
ranked_statuses AS (
  SELECT
    CAST(NULL AS STRING) AS event_id,
    CAST(NULL AS STRING) AS issue_id,
    CAST(NULL AS STRING) AS status,
    CAST(NULL AS STRING) AS decided_by,
    CAST(NULL AS STRING) AS deployment,
    CAST(NULL AS TIMESTAMP) AS decided_at,
    1 AS status_rank
),
ranked_fixes AS (
  SELECT
    CAST(NULL AS STRING) AS issue_id,
    CAST(NULL AS STRING) AS change_url,
    CAST(NULL AS STRING) AS deployment,
    CAST(NULL AS TIMESTAMP) AS deployed_at,
    CAST(NULL AS STRING) AS agent_version,
    1 AS fix_rank
)"""

# This does not read the view, which an earlier version may have created
# without a status.
_LISTED_SELECT = f"""\
summary AS (
{_SUMMARY_SELECT})
SELECT
  summary.*,
  fixes.change_url,
  fixes.deployment,
  fixes.deployed_at,
  fixes.agent_version
FROM summary
LEFT JOIN ranked_fixes AS fixes
  ON fixes.issue_id = summary.issue_id
  AND fixes.fix_rank = 1
WHERE @include_not_an_issue OR summary.status != 'not_an_issue'
"""

_LIST_ISSUES_SQL = f"""\
{_RANKED_CTES},
{_RANKED_STATUSES_CTE},
{_RANKED_FIXES_CTE},
{_REOPENINGS_CTE},
{_LISTED_SELECT}"""

_LIST_WITHOUT_EVENTS_SQL = f"""\
{_RANKED_CTES},
{_NO_EVENTS_CTES},
{_REOPENINGS_CTE},
{_LISTED_SELECT}"""

# Outcome rows have no experiment or labels, so one row can fit several
# sessions. It is compared with every diagnosed session, whatever its issue
# or time, and used only when it fits one of them and names it in full. An
# ``outcome_id`` that happened in several sessions says which of them no
# better. That is looked at per basis, so that a projected row can't take an
# observed one out of the ranking.
#
# A row that is unclear still says something about each session it fits: if it
# happened, no other row can make that session one in which it did not. Hence
# the three levels of ``session_results``: 2 happened, 1 may have, 0 did not.
#
# The caller's columns can ignore case too, so their collation is cleared.
_OUTCOMES_SQL = f"""\
{_RANKED_CTES},
affected AS (
  SELECT
    issues.issue_id,
    issues.title,
    evidence.identity_key
  FROM ranked_issues AS issues
  INNER JOIN ranked_evidence AS evidence
{_EVIDENCE_OF_ISSUE}
  WHERE issues.issue_rank = 1
    AND evidence.failure_time >= @period_start
    AND evidence.failure_time < @period_end
),
given_rows AS (
  SELECT
    COLLATE(session_id, '') AS session_id,
    COLLATE(user_id, '') AS user_id,
    COLLATE(root_agent_name, '') AS root_agent_name,
    COLLATE(outcome_id, '') AS outcome_id,
    happened,
    COLLATE(basis, '') AS basis
  FROM `{{outcomes}}`
  WHERE COLLATE(outcome, '') = @outcome
),
outcome_rows AS (
  SELECT
    session_id,
    user_id,
    root_agent_name,
    outcome_id,
    happened,
    basis,
    COUNT(*) AS row_count
  FROM given_rows
  GROUP BY
    session_id, user_id, root_agent_name, outcome_id, happened, basis
),
shared_ids AS (
  SELECT outcome_id, basis
  FROM outcome_rows
  WHERE happened AND outcome_id IS NOT NULL
  GROUP BY outcome_id, basis
  HAVING COUNT(*) > 1
),
fitted_rows AS (
  SELECT
    found.session_id,
    found.user_id,
    found.root_agent_name,
    found.outcome_id,
    found.happened,
    found.basis,
    found.row_count,
    diagnosed.identity_key,
    CASE
      WHEN (found.user_id IS NULL) = (diagnosed.user_id IS NULL)
        AND (found.root_agent_name IS NULL)
          = (diagnosed.root_agent_name IS NULL)
      THEN 1 ELSE 0
    END AS named_in_full,
    COUNT(*) OVER (
      PARTITION BY
        found.session_id,
        found.user_id,
        found.root_agent_name,
        found.outcome_id,
        found.happened,
        found.basis
    ) AS fitting_sessions
  FROM outcome_rows AS found
  INNER JOIN ranked_evidence AS diagnosed
    ON diagnosed.evidence_rank = 1
    AND diagnosed.session_id = found.session_id
    AND (found.user_id IS NULL OR diagnosed.user_id = found.user_id)
    AND (
      found.root_agent_name IS NULL
      OR diagnosed.root_agent_name = found.root_agent_name
    )
),
judged_rows AS (
  SELECT
    affected.issue_id,
    fitted.*,
    CASE
      WHEN fitted.happened IS NULL
        OR fitted.basis IS NULL
        OR fitted.basis NOT IN ('observed', 'projected')
      THEN 'rejected'
      WHEN fitted.fitting_sessions > 1
        OR fitted.named_in_full = 0
        OR (fitted.happened AND shared_ids.outcome_id IS NOT NULL)
      THEN 'unclear'
      ELSE 'used'
    END AS verdict
  FROM fitted_rows AS fitted
  INNER JOIN affected
    ON affected.identity_key = fitted.identity_key
  LEFT JOIN shared_ids
    ON shared_ids.outcome_id = fitted.outcome_id
    AND shared_ids.basis = fitted.basis
),
row_levels AS (
  SELECT
    identity_key,
    basis,
    CASE
      WHEN verdict = 'used' AND happened THEN 2
      WHEN verdict = 'unclear' AND happened THEN 1
      WHEN verdict = 'used' THEN 0
    END AS level
  FROM judged_rows
),
session_results AS (
  SELECT
    identity_key,
    MAX(CASE WHEN basis = 'observed' THEN level END) AS observed,
    MAX(CASE WHEN basis = 'projected' THEN level END) AS projected
  FROM row_levels
  GROUP BY identity_key
),
left_out_rows AS (
  SELECT DISTINCT
    issue_id,
    session_id,
    user_id,
    root_agent_name,
    outcome_id,
    happened,
    basis,
    row_count,
    verdict
  FROM judged_rows
  WHERE verdict IN ('rejected', 'unclear')
),
issue_unclear AS (
  SELECT issue_id, SUM(row_count) AS unclear
  FROM left_out_rows
  WHERE verdict = 'unclear'
  GROUP BY issue_id
),
left_out AS (
  SELECT
    SUM(CASE WHEN verdict = 'rejected' THEN row_count ELSE 0 END) AS rejected,
    SUM(CASE WHEN verdict = 'unclear' THEN row_count ELSE 0 END) AS unclear
  FROM (
    SELECT DISTINCT
      session_id,
      user_id,
      root_agent_name,
      outcome_id,
      happened,
      basis,
      row_count,
      verdict
    FROM left_out_rows
  ) AS counted_once
)
SELECT
  affected.issue_id,
  affected.title,
  COUNT(*) AS affected_sessions,
  SUM(CASE WHEN results.observed IN (0, 2) THEN 1 ELSE 0 END)
    AS known_sessions,
  SUM(CASE WHEN results.observed = 2 THEN 1 ELSE 0 END) AS observed_sessions,
  SUM(CASE WHEN results.projected IN (0, 2) THEN 1 ELSE 0 END)
    AS forecast_sessions,
  SUM(CASE WHEN results.projected = 2 THEN 1 ELSE 0 END)
    AS projected_sessions,
  COALESCE(MAX(issue_unclear.unclear), 0) AS issue_unclear_rows,
  COALESCE(MAX(left_out.rejected), 0) AS rejected_rows,
  COALESCE(MAX(left_out.unclear), 0) AS unclear_rows
FROM affected
LEFT JOIN session_results AS results
  ON results.identity_key = affected.identity_key
LEFT JOIN issue_unclear
  ON issue_unclear.issue_id = affected.issue_id
CROSS JOIN left_out
GROUP BY affected.issue_id, affected.title
"""

_CHECKS_DDL = """\
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.agent_session_checks` (
  check_id STRING,
  identity_key STRING,
  session_id STRING,
  user_id STRING,
  root_agent_name STRING,
  app_name STRING,
  experiment_id STRING,
  scope_key STRING,
  session_time TIMESTAMP,
  checked_at TIMESTAMP,
  result STRING,
  judge_status STRING,
  agent_version STRING,
  taxonomy_version STRING,
  rules_version STRING,
  judge_id STRING,
  sdk_version STRING,
  created_at TIMESTAMP
)
"""

# The order is the one agent_issues_summary uses for diagnoses.
_CHECKED_SESSIONS_VIEW_SQL = """\
CREATE VIEW IF NOT EXISTS `{project}.{dataset}.agent_checked_sessions` AS
WITH ranked_checks AS (
  SELECT
    *,
    ROW_NUMBER() OVER (
      PARTITION BY identity_key
      ORDER BY session_time DESC, checked_at DESC, created_at DESC,
        check_id DESC
    ) AS check_rank
  FROM `{project}.{dataset}.agent_session_checks`
)
SELECT
  identity_key,
  session_id,
  user_id,
  root_agent_name,
  app_name,
  experiment_id,
  scope_key,
  session_time,
  checked_at,
  result,
  judge_status,
  agent_version,
  taxonomy_version,
  rules_version,
  judge_id,
  sdk_version
FROM ranked_checks
WHERE check_rank = 1
"""

# The same order as the view above. The queries of this module don't read the
# view: one that an earlier version created keeps its old order.
_RANKED_CHECKS_CTE = """\
ranked_checks AS (
  SELECT
    COLLATE(identity_key, '') AS identity_key,
    COLLATE(root_agent_name, '') AS root_agent_name,
    session_time,
    COLLATE(result, '') AS result,
    COLLATE(rules_version, '') AS rules_version,
    COLLATE(sdk_version, '') AS sdk_version,
    COLLATE(taxonomy_version, '') AS taxonomy_version,
    COLLATE(judge_id, '') AS judge_id,
    checked_at,
    ROW_NUMBER() OVER (
      PARTITION BY COLLATE(identity_key, '')
      ORDER BY session_time DESC, checked_at DESC, created_at DESC,
        COLLATE(check_id, '') DESC
    ) AS check_rank
  FROM `{project}.{dataset}.agent_session_checks`
)"""

_FIX_SQL = f"""\
WITH {_RANKED_FIXES_CTE}
SELECT change_url, deployment, deployed_at, agent_version
FROM ranked_fixes
WHERE issue_id = @issue_id
  AND deployment = @deployment
  AND fix_rank = 1
"""

# Each session is counted once, by the check that saw the most of it and, of
# those, by the newest. It is on one side of the deployment: one with the issue
# by the time it failed, any other by the time of its last row.
#
# A check row does not say which failure it found, so that comes from the
# session's diagnosis, if that belongs to the check: the same judge and
# categories, a failure that the check saw, and made from the session up to the
# check's last row or further. When it was made does not tell: a diagnosis that
# saw only an earlier failure can be stored after the check. A clear failure
# without one could be this issue. It is kept apart, never taken for a session
# without the issue. Only the time of the last row is compared, so two batches
# that saw different rows up to the same time look the same.
#
# A failure after the last row that the check saw is one that has no check. So
# is any failure if the check has no time, since nothing says that it saw it.
# And so is one that a check did not find, if its diagnosis saw more of the
# session, whichever was made last, or as much and was made later: the check of
# that look was not recorded. A diagnosis that saw less than the check is no
# such look.
# A check that did not finish stays pending, though, if that failure is from an
# earlier period than its session: a later failure may still be undiagnosed.
#
# ``check_finished`` keeps the versions of a finished check in the comparison,
# also if a newer diagnosis replaced its result. It goes by the time of the
# check's session, not by that of the failure: the two can lie on different
# sides of the baseline's start.
_CHECK_ISSUE_SQL = f"""\
{_RANKED_CTES},
{_RANKED_CHECKS_CTE},
diagnoses AS (
  SELECT
    evidence.identity_key,
    evidence.match_status,
    evidence.taxonomy_version,
    evidence.judge_id,
    evidence.session_time,
    evidence.failure_time,
    evidence.diagnosed_at,
    issues.issue_id IS NOT NULL AS has_issue
  FROM ranked_evidence AS evidence
  LEFT JOIN ranked_issues AS issues
{_EVIDENCE_OF_ISSUE}
    AND issues.issue_rank = 1
    AND issues.issue_id = @issue_id
  WHERE evidence.evidence_rank = 1
),
checked AS (
  SELECT
    checks.*,
    diagnoses.failure_time,
    diagnoses.diagnosed_at,
    diagnoses.session_time AS diagnosis_session_time,
    COALESCE(diagnoses.has_issue, FALSE) AS has_issue,
    COALESCE(
      diagnoses.match_status = 'matchable'
        AND diagnoses.failure_time <= checks.session_time
        AND diagnoses.session_time >= checks.session_time
        AND COALESCE(diagnoses.judge_id, '') = COALESCE(checks.judge_id, '')
        AND COALESCE(diagnoses.taxonomy_version, '')
          = COALESCE(checks.taxonomy_version, ''),
      FALSE
    ) AS is_diagnosed
  FROM ranked_issues AS issues
  INNER JOIN ranked_checks AS checks
    ON checks.root_agent_name = issues.root_agent_name
    AND checks.check_rank = 1
  LEFT JOIN diagnoses
    ON diagnoses.identity_key = checks.identity_key
  WHERE issues.issue_rank = 1
    AND issues.issue_id = @issue_id
),
kinds AS (
  SELECT
    *,
    CASE
      WHEN has_issue AND (session_time IS NULL OR failure_time > session_time)
      THEN 'not_checked'
      WHEN has_issue
        AND result = 'not_finished'
        AND (
          failure_time < @baseline_start
          OR (failure_time < @deployed_at AND session_time >= @deployed_at)
        )
      THEN 'not_finished'
      WHEN has_issue
        AND result != 'failed_clear'
        AND (
          COALESCE(diagnosis_session_time > session_time, FALSE)
          OR (
            COALESCE(diagnosis_session_time = session_time, TRUE)
            AND diagnosed_at > checked_at
          )
        )
      THEN 'not_checked'
      WHEN result = 'passed' THEN 'other'
      WHEN result = 'failed_clear' AND is_diagnosed AND has_issue
      THEN 'affected'
      WHEN result = 'failed_clear' AND is_diagnosed THEN 'other'
      WHEN result = 'failed_clear' THEN 'not_diagnosed'
      WHEN result = 'failed_unclear' THEN 'unclear'
      WHEN result = 'excluded' THEN 'excluded'
      ELSE 'not_finished'
    END AS kind
  FROM checked
),
sessions AS (
  SELECT
    CASE
      WHEN kind IN ('affected', 'not_checked') THEN failure_time
      ELSE session_time
    END AS counted_at,
    kind,
    COALESCE(
      session_time >= @baseline_start
        AND result IN ('passed', 'failed_clear', 'failed_unclear', 'excluded'),
      FALSE
    ) AS check_finished,
    rules_version,
    sdk_version,
    taxonomy_version,
    judge_id
  FROM kinds
  UNION ALL
  SELECT
    diagnoses.failure_time AS counted_at,
    'not_checked' AS kind,
    FALSE AS check_finished,
    CAST(NULL AS STRING) AS rules_version,
    CAST(NULL AS STRING) AS sdk_version,
    CAST(NULL AS STRING) AS taxonomy_version,
    CAST(NULL AS STRING) AS judge_id
  FROM diagnoses
  LEFT JOIN ranked_checks AS checks
    ON checks.identity_key = diagnoses.identity_key
    AND checks.check_rank = 1
  WHERE diagnoses.has_issue
    AND checks.identity_key IS NULL
)
SELECT
  CASE WHEN counted_at < @deployed_at THEN 'before' ELSE 'after' END AS period,
  kind,
  check_finished,
  rules_version,
  sdk_version,
  taxonomy_version,
  judge_id,
  COUNT(CASE WHEN counted_at >= @baseline_start THEN 1 END) AS session_count
FROM sessions
WHERE counted_at >= @baseline_start OR check_finished
GROUP BY
  period,
  kind,
  check_finished,
  rules_version,
  sdk_version,
  taxonomy_version,
  judge_id
"""

# Another judge can be the reason that a session is excluded, so its versions
# count too. COUNT skips nulls: a session that passed has no judge and no
# categories. An unnamed version of the rules or the SDK counts as one.
#
# The diagnosis that counts for a clear failure decides its issue, or that it has
# none, and can be recorded without a new check. So its versions count too.
#
# Diagnoses can be older than the table of checks, so without a check ``is_new``
# goes by the failure time. With a check that is no longer ``failed_clear``, the
# session is not one of the issue, here as in the counts.
_AFTER_FIX_SQL = f"""\
{_RANKED_CTES},
{_RANKED_CHECKS_CTE},
agent_checks AS (
  SELECT *
  FROM ranked_checks
  WHERE check_rank = 1
    AND root_agent_name = @root_agent_name
),
checked AS (
  SELECT *, session_time >= @deployed_at AS is_after
  FROM agent_checks
  WHERE session_time >= @period_start AND session_time < @period_end
),
totals AS (
  SELECT
    COUNT(
      CASE
        WHEN NOT is_after AND result IN ('passed', 'failed_clear') THEN 1
      END
    ) AS checked_before,
    COUNT(
      CASE WHEN is_after AND result IN ('passed', 'failed_clear') THEN 1 END
    ) AS checked_after,
    COUNT(CASE WHEN NOT is_after AND result = 'failed_unclear' THEN 1 END)
      AS unclear_before,
    COUNT(CASE WHEN is_after AND result = 'failed_unclear' THEN 1 END)
      AS unclear_after,
    COUNT(CASE WHEN NOT is_after AND result = 'failed_clear' THEN 1 END)
      AS failed_clear_before,
    COUNT(CASE WHEN is_after AND result = 'failed_clear' THEN 1 END)
      AS failed_clear_after,
    COUNT(CASE WHEN NOT is_after AND result = 'excluded' THEN 1 END)
      AS excluded_before,
    COUNT(CASE WHEN is_after AND result = 'excluded' THEN 1 END)
      AS excluded_after,
    COUNT(CASE WHEN NOT is_after AND result = 'not_finished' THEN 1 END)
      AS not_finished_before,
    COUNT(CASE WHEN is_after AND result = 'not_finished' THEN 1 END)
      AS not_finished_after
  FROM checked
),
versions AS (
  SELECT
    COUNT(DISTINCT taxonomy_version) AS taxonomy_version,
    COUNT(DISTINCT COALESCE(rules_version, '')) AS rules_version,
    COUNT(DISTINCT judge_id) AS judge_id,
    COUNT(DISTINCT COALESCE(sdk_version, '')) AS sdk_version
  FROM (
    SELECT taxonomy_version, rules_version, judge_id, sdk_version
    FROM checked
    WHERE result != 'not_finished'
    UNION ALL
    SELECT
      evidence.taxonomy_version,
      checked.rules_version,
      evidence.judge_id,
      checked.sdk_version
    FROM checked
    INNER JOIN ranked_evidence AS evidence
      ON evidence.identity_key = checked.identity_key
      AND evidence.evidence_rank = 1
    WHERE checked.result = 'failed_clear'
  ) AS used
),
issue_counts AS (
  SELECT
    issues.issue_id,
    issues.title,
    MIN(
      CASE
        WHEN newest.result IS NULL THEN evidence.failure_time
        WHEN newest.result = 'failed_clear' THEN newest.session_time
      END
    ) >= @deployed_at AS is_new,
    COUNT(CASE WHEN NOT checked.is_after THEN 1 END) AS affected_before,
    COUNT(CASE WHEN checked.is_after THEN 1 END) AS affected_after,
    COUNT(
      CASE
        WHEN checked.is_after AND evidence.failure_time < @deployed_at THEN 1
      END
    ) AS prior_failure_sessions
  FROM ranked_issues AS issues
  LEFT JOIN ranked_evidence AS evidence
{_EVIDENCE_OF_ISSUE}
  LEFT JOIN agent_checks AS newest
    ON newest.identity_key = evidence.identity_key
  LEFT JOIN checked
    ON checked.identity_key = evidence.identity_key
    AND checked.result = 'failed_clear'
  WHERE issues.issue_rank = 1
    AND issues.root_agent_name = @root_agent_name
  GROUP BY issues.issue_id, issues.title
)
SELECT *
FROM issue_counts
CROSS JOIN totals
CROSS JOIN versions
"""

_CHECK_VERSIONS = (
    "taxonomy_version",
    "rules_version",
    "judge_id",
    "sdk_version",
)

# The view reads all three tables, so it comes last.
_ISSUE_OBJECTS = (_EVIDENCE_DDL, _ISSUES_DDL, _EVENTS_DDL, _SUMMARY_VIEW_SQL)
_CHECK_OBJECTS = (_CHECKS_DDL, _CHECKED_SESSIONS_VIEW_SQL)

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

# A deployment names one fix of an issue. A status event names one only if a
# check of a recorded fix closed the issue, and is not refused for it.
_INSERT_EVENT_SQL = """\
INSERT INTO `{project}.{dataset}.agent_issue_events` (
  event_id, issue_id, event_type, status, reason, decided_by, person_name,
  decided_at, change_url, deployment, deployed_at, agent_version, created_at
)
SELECT
  @event_id, @issue_id, @event_type, @status, @reason, @decided_by,
  @person_name, @decided_at, @change_url, @deployment, @deployed_at,
  @agent_version, @created_at
FROM (SELECT 1 AS one_row)
WHERE EXISTS (
  SELECT 1 FROM `{project}.{dataset}.agent_issues`
  WHERE COLLATE(issue_id, '') = @issue_id
)
AND NOT EXISTS (
  SELECT 1 FROM `{project}.{dataset}.agent_issue_events`
  WHERE COLLATE(event_id, '') = @event_id
    OR (
      @event_type = 'fix'
      AND COLLATE(event_type, '') = 'fix'
      AND COLLATE(issue_id, '') = @issue_id
      AND COLLATE(deployment, '') = @deployment
    )
)
"""

# The status that counts now, and whether a check of this deployment closed the
# issue before. One row, also for an issue without a status event.
#
# What a newer failure is depends on who closed the issue. A check looked at
# every session since a deployment, and that is the one of its own fix, which
# need not be the one asked for now.
_CURRENT_STATUS_SQL = f"""\
WITH {_RANKED_STATUSES_CTE},
{_RANKED_FIXES_CTE}
SELECT
  COALESCE(statuses.event_id, '') AS event_id,
  COALESCE(statuses.status, 'open') AS status,
  statuses.decided_at,
  fixes.deployment AS closed_deployment,
  fixes.deployed_at,
  (
    SELECT COUNT(*) FROM ranked_statuses
    WHERE issue_id = @issue_id
      AND status = 'resolved'
      AND deployment = @deployment
  ) AS closed_before
FROM (SELECT @issue_id AS issue_id) AS asked
LEFT JOIN ranked_statuses AS statuses
  ON statuses.issue_id = asked.issue_id
  AND statuses.status_rank = 1
LEFT JOIN ranked_fixes AS fixes
  ON fixes.issue_id = statuses.issue_id
  AND fixes.deployment = statuses.deployment
  AND fixes.fix_rank = 1
"""

# An event of ``update_issue_from_check`` rests on the status that it read. If
# another one counts by now, a person may have decided, so nothing is written.
_INSERT_DECISION_SQL = f"""\
{_INSERT_EVENT_SQL}\
AND @seen_event_id = COALESCE(
  (
    WITH {_RANKED_STATUSES_CTE}
    SELECT event_id FROM ranked_statuses
    WHERE issue_id = @issue_id AND status_rank = 1
  ),
  ''
)
"""

# Asked only when the insert above did not say that it wrote a row.
_STORED_SQL = """\
SELECT
  (
    SELECT COUNT(*) FROM `{project}.{dataset}.agent_issues`
    WHERE COLLATE(issue_id, '') = @issue_id
  ) AS issue_rows,
  (
    SELECT COUNT(*) FROM `{project}.{dataset}.agent_issue_events`
    WHERE COLLATE(event_id, '') = @event_id
  ) AS event_rows,
  (
    SELECT COUNT(*) FROM `{project}.{dataset}.agent_issue_events`
    WHERE COLLATE(event_type, '') = 'fix'
      AND COLLATE(issue_id, '') = @issue_id
      AND COLLATE(deployment, '') = @deployment
  ) AS deployment_rows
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
      diagnoses: of those that saw as much of a session, the newest counts.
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


@dataclasses.dataclass(frozen=True)
class CheckedSession:
  """One session that was checked, whether it failed or not.

  Attributes:
    session_events: the ``agent_events`` rows that were checked.
    identity: ``Trace.identity`` of the resolved trace.
    scope: ``Trace.scope`` of the resolved trace, as in ``DiagnosedSession``.
    failed: whether the caller's own check found a failure. Leave out a
      session whose own check did not run.
    diagnosis: the diagnosis of a failed session. None means that there is
      none yet, which is stored as ``not_finished`` and never as ``passed``.
    agent_version: the version of the agent that ran, if known. The SDK does
      not read one from the rows.
    rules_version: the caller's name for the version of their own check, and
      of the ``checks`` and profile passed to the rules.
    checked_at: when the check ran, with a time zone. Defaults to the time
      ``record_checked_sessions`` is called. Set it when recording an older
      check: of those that saw as much of a session, the newest counts.
  """

  session_events: Sequence[Mapping[str, Any]]
  identity: TraceIdentity
  scope: TraceScope
  failed: bool
  diagnosis: Optional[SessionDiagnosis] = None
  agent_version: Optional[str] = None
  rules_version: Optional[str] = None
  checked_at: Optional[datetime] = None


@dataclasses.dataclass(frozen=True)
class RecordedCheck:
  """How one check was stored.

  ``result`` is ``passed``, ``failed_clear``, ``failed_unclear``,
  ``excluded`` or ``not_finished``.
  """

  identity_key: str
  result: str


@dataclasses.dataclass(frozen=True)
class IssueOutcome:
  """How often one issue was seen with an outcome in a period.

  Attributes:
    issue_id: the issue's ID in ``agent_issues``.
    title: its title.
    affected_sessions: sessions of the issue that failed in the period.
    known_sessions: those with an observed result, whether it happened or not.
      A session that an unclear row says it may have happened in is not known,
      unless another row settles that it did.
    observed_sessions: those in which the outcome was observed. None means no
      data: no session has an observed result.
    projected_sessions: those in which it is projected. None means that no
      session has a projection. A session can be in both columns.
    unclear_rows: rows that fit a session of the issue and were left out as
      unclear. A row can fit sessions of several issues, so these numbers can
      add up to more than ``OutcomeRanking.unclear_rows``.
  """

  issue_id: str
  title: str
  affected_sessions: int
  known_sessions: int
  observed_sessions: Optional[int]
  projected_sessions: Optional[int]
  unclear_rows: int


@dataclasses.dataclass(frozen=True)
class OutcomeRanking:
  """The issues of a period, ranked by sessions seen with an outcome.

  Attributes:
    outcome: the outcome that was counted.
    start: the first moment of the period.
    end: the first moment after it.
    issues: ranked; the issues without an observed result come last.
    rejected_rows: rows left out because ``basis`` is not ``observed`` or
      ``projected``, or ``happened`` is null.
    unclear_rows: rows left out because they could belong to more than one
      session. Each is counted once.
  """

  outcome: str
  start: datetime
  end: datetime
  issues: tuple[IssueOutcome, ...]
  rejected_rows: int
  unclear_rows: int

  def summary(self) -> str:
    """The ranking as text."""
    lines = [
        f"Issues seen with {self.outcome!r}, by sessions",
        f"Failed from {_utc(self.start)} until before {_utc(self.end)}",
    ]
    for rank, issue in enumerate(self.issues, 1):
      affected = f"{issue.affected_sessions} affected"
      if issue.observed_sessions is None:
        place, observed = "-", f"no data ({affected})"
      else:
        place = f"{rank}."
        observed = (
            f"{issue.observed_sessions} of {issue.known_sessions} known"
            f" ({affected})"
        )
      projected = (
          "no data"
          if issue.projected_sessions is None
          else issue.projected_sessions
      )
      unclear = f", {issue.unclear_rows} unclear" if issue.unclear_rows else ""
      lines.append(
          f"{place} {issue.title}: observed {observed},"
          f" projected {projected}{unclear}"
      )
    if not self.issues:
      lines.append("No issue has a failed session in this period.")
    lines.append(
        f"Rows left out: {self.rejected_rows} rejected,"
        f" {self.unclear_rows} unclear"
    )
    lines.append("Seen with an issue does not mean caused by it.")
    return "\n".join(lines)


@dataclasses.dataclass(frozen=True)
class IssueFix:
  """One change that was meant to fix an issue.

  ``deployment`` is unique among the fixes of an issue, so it selects one.
  """

  url: str
  deployment: str
  deployed_at: datetime
  agent_version: Optional[str]


@dataclasses.dataclass(frozen=True)
class ListedIssue:
  """One issue, as in ``agent_issues_summary``, with its fixes.

  ``tool`` is None when the failure is not on a tool call. ``first_seen`` and
  ``last_seen`` are None when no session matches. ``fixes`` are sorted by
  ``deployed_at``, then by deployment name. ``resolved_by`` is ``person`` or
  ``production_check`` while the issue is ``resolved``, otherwise None.
  ``reopened_count`` is how often it went from ``resolved`` back to ``open`` or
  ``in_progress``.
  """

  issue_id: str
  title: str
  definition: str
  root_agent_name: str
  failure_category: str
  rule_id: str
  tool: Optional[str]
  status: str
  first_seen: Optional[datetime]
  last_seen: Optional[datetime]
  session_count: int
  fixes: tuple[IssueFix, ...]
  resolved_by: Optional[str] = None
  reopened_count: int = 0


@dataclasses.dataclass(frozen=True)
class IssuePeriod:
  """The sessions of an issue's root agent on one side of a deployment.

  Only ``checked_sessions`` and the ``affected_sessions`` among them make the
  rate. A session in one of the other numbers says nothing certain about the
  issue, so it does not count as one without it.

  Attributes:
    checked_sessions: those that passed, or failed with a clear cause.
    affected_sessions: those of them that have the issue.
    unclear_sessions: failed, and the cause is not clear.
    unfinished_sessions: failed, and the check did not finish.
    undiagnosed_sessions: failed with a clear cause, but no stored diagnosis
      belongs to the check that counts, so nothing says which issue it is.
    excluded_sessions: the judge excluded them.
    unchecked_sessions: have the issue, but no check that saw the failure is
      stored.
  """

  checked_sessions: int
  affected_sessions: int
  unclear_sessions: int
  unfinished_sessions: int
  undiagnosed_sessions: int
  excluded_sessions: int
  unchecked_sessions: int

  @property
  def rate(self) -> Optional[float]:
    """The share of checked sessions with the issue. None without any."""
    if not self.checked_sessions:
      return None
    return self.affected_sessions / self.checked_sessions


@dataclasses.dataclass(frozen=True)
class IssueCheck:
  """Whether an issue stopped after a fix was deployed.

  Attributes:
    issue_id: the issue.
    fix: the fix that was checked.
    baseline_start: the first moment of ``before``.
    answer: ``still_happening``, ``not_enough_data`` or ``stopped``.
    reasons: why there is not enough data, otherwise empty. One or more of
      ``no_baseline``, ``too_few_sessions``, ``checks_not_finished``,
      ``diagnoses_not_recorded`` and ``checks_changed``.
    changed: for ``checks_changed``, the version columns of
      ``agent_session_checks`` with more than one value.
    before: the sessions before the deployment.
    after: the sessions since.
    sessions_needed: how many checked sessions without the issue ``stopped``
      takes. None without an earlier rate.
  """

  issue_id: str
  fix: IssueFix
  baseline_start: datetime
  answer: str
  reasons: tuple[str, ...]
  changed: tuple[str, ...]
  before: IssuePeriod
  after: IssuePeriod
  sessions_needed: Optional[int]

  def summary(self) -> str:
    """The answer and its numbers as text."""
    details = {
        CHECKS_CHANGED: f"{CHECKS_CHANGED}: {', '.join(self.changed)}",
    }
    why = "; ".join(details.get(reason, reason) for reason in self.reasons)
    lines = [
        f"{self.answer} ({why})" if why else self.answer,
        f"Fix {self.fix.deployment!r}, deployed {_utc(self.fix.deployed_at)}",
    ]
    for name, period in (("Before", self.before), ("After", self.after)):
      rate = "no rate" if period.rate is None else f"{period.rate:.1%}"
      left_out = [
          f"{count} {label}"
          for count, label in (
              (period.unclear_sessions, "with an unclear cause"),
              (period.unfinished_sessions, "not finished"),
              (period.undiagnosed_sessions, "without a stored diagnosis"),
              (period.excluded_sessions, "excluded"),
              (period.unchecked_sessions, "with the issue but no check"),
          )
          if count
      ]
      lines.append(
          f"{name}: {period.affected_sessions} of"
          f" {period.checked_sessions} checked sessions ({rate})"
          + (f"; left out: {', '.join(left_out)}" if left_out else "")
      )
    needed = self.sessions_needed
    lines.append(
        "Sessions needed after the fix: "
        + ("unknown without an earlier rate" if needed is None else str(needed))
    )
    lines.append("Stopped after a fix does not mean stopped by it.")
    return "\n".join(lines)


@dataclasses.dataclass(frozen=True)
class IssueUpdate:
  """What a check does to the status of an issue, or would do.

  Attributes:
    check: the check itself.
    status: the status before this call.
    action: ``close``, ``reopen`` or ``none``. An issue that is already
      ``resolved`` is closed again if it failed since and this fix stopped it.
    reason: for ``none``, why: ``not_an_issue``, ``not_stopped``,
      ``closed_before`` or ``no_new_failure``. For the others, the text that
      is stored with the event.
    applied: whether an event was written. False for a preview.
  """

  check: IssueCheck
  status: str
  action: str
  reason: str
  applied: bool

  def summary(self) -> str:
    """What is done, or would be, and the check as text."""
    if self.action == ACTION_NONE:
      first = f"Nothing to do: the issue is {self.status} ({self.reason})"
    else:
      new = ISSUE_RESOLVED if self.action == ACTION_CLOSE else ISSUE_OPEN
      if new == self.status:
        first = (
            f"{'Kept' if self.applied else 'Would keep'} the status {new}, now"
            f" closed by deployment {self.check.fix.deployment!r}"
        )
      else:
        first = (
            f"{'Changed' if self.applied else 'Would change'} the status from"
            f" {self.status} to {new}"
        )
    if self.action == ACTION_REOPEN:
      # The check is of the fix that was asked for, and need not say why.
      first = f"{first}\n{self.reason}"
    return f"{first}\n{self.check.summary()}"


@dataclasses.dataclass(frozen=True)
class CheckedPeriod:
  """The checked sessions of one agent on one side of a deployment.

  Attributes:
    start: the first moment of the period.
    end: the first moment after it.
    checked_sessions: those with the result ``passed`` or ``failed_clear``,
      which every rate is out of.
    unmatched_sessions: those of ``checked_sessions`` that are ``failed_clear``
      and in no issue.
    unclear_sessions: those that failed with an unclear cause.
    excluded_sessions: those that the judge excluded.
    not_finished_sessions: those that failed and whose check did not finish.
  """

  start: datetime
  end: datetime
  checked_sessions: int
  unmatched_sessions: int
  unclear_sessions: int
  excluded_sessions: int
  not_finished_sessions: int


@dataclasses.dataclass(frozen=True)
class IssueChange:
  """One issue before and after a deployment.

  Attributes:
    issue_id: the issue's ID in ``agent_issues``.
    title: its title.
    affected_before: its sessions among the checked ones before.
    affected_after: its sessions among the checked ones after.
    prior_failure_sessions: those of ``affected_after`` that failed before the
      deployment. They stay in the rate.
    rate_before: percent of the checked sessions before. None when there are
      none.
    rate_after: the same after.
    change: ``rate_after`` minus ``rate_before``, in percentage points. None
      when either is.
    mark: see ``issues_after_fix``. None for the fixed issue, and when the
      periods can't be compared.
  """

  issue_id: str
  title: str
  affected_before: int
  affected_after: int
  prior_failure_sessions: int
  rate_before: Optional[float]
  rate_after: Optional[float]
  change: Optional[float]
  mark: Optional[str]


@dataclasses.dataclass(frozen=True)
class IssuesAfterFix:
  """The issues of one agent before and after a fix of one of them.

  Attributes:
    deployment: the name of the fix's deployment.
    before: the period that ends with the deployment.
    after: the period of the same length that starts with it.
    fixed: the fixed issue.
    others: every other issue of the agent, the largest increase first.
    changed_versions: what was not the same for all checks and diagnoses of
      both periods: ``taxonomy_version``, ``rules_version``, ``judge_id`` or
      ``sdk_version``. If there is any, the periods can't be compared.
    min_sessions: the limit that ``issues_after_fix`` was given.
  """

  deployment: str
  before: CheckedPeriod
  after: CheckedPeriod
  fixed: IssueChange
  others: tuple[IssueChange, ...]
  changed_versions: tuple[str, ...]
  min_sessions: int

  def summary(self) -> str:
    """The comparison as text."""
    lines = [f"Issues after the fix in {self.deployment!r}"]
    for name, period in (("Before", self.before), ("After", self.after)):
      lines.append(
          f"{name}: from {_utc(period.start)} until before"
          f" {_utc(period.end)}, {period.checked_sessions} checked"
          f" ({period.unmatched_sessions} failed without a matching issue),"
          f" {period.unclear_sessions} unclear,"
          f" {period.excluded_sessions} excluded,"
          f" {period.not_finished_sessions} not finished"
      )
    if self.changed_versions:
      lines.append(
          "The periods can't be compared. Not the same for all checks"
          " and diagnoses: " + ", ".join(self.changed_versions)
      )
    for issue in (self.fixed, *self.others):
      place = "fixed" if issue is self.fixed else issue.mark or "-"
      sides = [
          f"{affected} of {period.checked_sessions}"
          + ("" if rate is None else f" ({rate:.1f}%)")
          for affected, period, rate in (
              (issue.affected_before, self.before, issue.rate_before),
              (issue.affected_after, self.after, issue.rate_after),
          )
      ]
      change = "" if issue.change is None else f", {issue.change:+.2f} points"
      prior = (
          f", {issue.prior_failure_sessions} of the sessions after it had"
          " already failed before the deployment"
          if issue.prior_failure_sessions
          else ""
      )
      few = (
          f", fewer than {self.min_sessions} checked sessions in a period"
          if issue is self.fixed
          and min(self.before.checked_sessions, self.after.checked_sessions)
          < self.min_sessions
          else ""
      )
      lines.append(
          f"{place}: {issue.title}: {' -> '.join(sides)}{change}{prior}{few}"
      )
    lines.append(
        "After the fix does not mean because of it. Traffic may have changed"
        " too."
    )
    return "\n".join(lines)


def record_diagnoses(
    client: Client, sessions: Sequence[DiagnosedSession]
) -> tuple[RecordedDiagnosis, ...]:
  """Append one ``agent_issue_evidence`` row per diagnosis.

  Every input is checked before anything is sent. Recording a diagnosis
  again adds a row but no session: the view counts each identity once, by
  the diagnosis that saw the most of it and, of those, by the newest. A failed
  call can therefore be repeated.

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
  for session in sessions:
    row, result = _evidence_row(session, now)
    rows.append(row)
    recorded.append(result)
  _append_rows(
      client,
      _ISSUE_OBJECTS,
      EVIDENCE_TABLE,
      rows,
      "evidence_id",
      "diagnosed_at",
  )
  return tuple(recorded)


def record_checked_sessions(
    client: Client, sessions: Sequence[CheckedSession]
) -> tuple[RecordedCheck, ...]:
  """Append one ``agent_session_checks`` row per checked session.

  Every input is checked before anything is sent. Checking a session again
  adds a row but no session: ``agent_checked_sessions`` shows each identity
  once, by the check that saw the most of it and, of those, by the newest.
  That repairs the record after an outage, and a failed call can be repeated.

  A failed session is stored as ``failed_clear`` when ``record_diagnoses``
  would store its diagnosis as matchable, and as ``failed_unclear`` when the
  judge finished but the diagnosis would wait. Without a judge, or when it
  returned an error or an invalid reply, it is ``not_finished``.

  Returns:
    How each session was stored, in the order given.

  Raises:
    TypeError: an identity, scope, ``failed`` or ``checked_at`` has the wrong
      type.
    ValueError: the diagnosis, rows, identity and scope do not describe one
      session, a session that did not fail has a diagnosis, a version is
      not a non-blank text, ``checked_at`` has no time zone, or two checks of one session
      have the same time.
    RuntimeError: BigQuery refused rows. Errors of the request itself are
      raised as the client's own exceptions.
  """
  now = datetime.now(timezone.utc)
  rows = [_check_row(session, now) for session in sessions]
  _append_rows(
      client, _CHECK_OBJECTS, CHECKS_TABLE, rows, "check_id", "checked_at"
  )
  return tuple(
      RecordedCheck(row["identity_key"], row["result"]) for row in rows
  )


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
  _create_objects(client, _ISSUE_OBJECTS)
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


def set_issue_status(
    client: Client,
    issue_id: str,
    status: str,
    *,
    reason: str,
    decided_by: Optional[str] = None,
    decided_at: Optional[datetime] = None,
    person_name: Optional[str] = None,
) -> None:
  """Append a status event to ``agent_issue_events``.

  The issue's status is that of its latest ``decided_at``. On equal times it
  is the first of ``open``, ``in_progress``, ``resolved`` and
  ``not_an_issue``, so a tie never hides an issue.

  An event with the same issue, values and ``decided_at`` as a stored one
  writes nothing. Pass ``decided_at`` if you may repeat the call: without it
  each call is a decision of its own, at the time of this computer's clock.

  Args:
    client: names the project and dataset of the issue tables.
    issue_id: the ID that ``create_issue`` returned.
    status: ``open``, ``in_progress``, ``resolved`` or ``not_an_issue``.
    reason: why. It is stored as given.
    decided_by: ``person`` or ``production_check``. Required for
      ``resolved``, and only allowed there.
    decided_at: when it was decided, with a time zone. Defaults to now.
    person_name: who decided it. It is stored only if it is passed, and never
      read from credentials.

  Raises:
    TypeError: ``decided_at`` is not a datetime.
    ValueError: a value is not one of those above or is blank, ``decided_at``
      has no time zone or is in the future, or the issue does not exist.
    RuntimeError: BigQuery stored nothing, twice, and there is no reason for
      it in the tables. The call can be repeated.

  Errors of BigQuery are raised as the client's own exceptions.
  """
  if status not in _ISSUE_STATUSES:
    raise ValueError(f"status {status!r} is not one of {_ISSUE_STATUSES!r}")
  if not _is_name(reason):
    raise ValueError("reason must be non-blank text")
  if status == ISSUE_RESOLVED:
    if decided_by not in _DECIDERS:
      raise ValueError(
          f"a resolved issue needs decided_by, one of {_DECIDERS!r}"
      )
  elif decided_by is not None:
    raise ValueError("decided_by is only for the status 'resolved'")
  if person_name is not None:
    if not _is_name(person_name):
      raise ValueError("person_name must be non-blank text or None")
    if decided_by == DECIDED_BY_PRODUCTION_CHECK:
      raise ValueError("a production check has no person_name")
  now = datetime.now(timezone.utc)
  _append_event(
      client,
      now,
      issue_id=issue_id,
      event_type=EVENT_STATUS,
      status=status,
      reason=reason,
      decided_by=decided_by,
      person_name=person_name,
      decided_at=(
          now if decided_at is None else _past("decided_at", decided_at, now)
      ),
  )


def record_fix(
    client: Client,
    issue_id: str,
    *,
    url: str,
    deployment: str,
    deployed_at: Optional[datetime] = None,
    agent_version: Optional[str] = None,
) -> None:
  """Append a fix that reached production to ``agent_issue_events``.

  This does not change the issue's status. Recording the same fix again
  writes nothing.

  Args:
    client: names the project and dataset of the issue tables.
    issue_id: the ID that ``create_issue`` returned.
    url: a link to the change, starting with ``https://`` or ``http://`` and
      a host.
    deployment: your name for the deployment. It selects this fix among those
      of the issue, so another fix of the issue can't have it.
    deployed_at: required: when the change reached production, with a time
      zone. That is not when it was merged, and the SDK can't tell the two
      apart.
    agent_version: the version of the agent that was deployed, if known.

  Raises:
    TypeError: ``deployed_at`` is not a datetime.
    ValueError: ``deployed_at`` is missing, has no time zone or is in the
      future, another value is blank or not a link, the issue does not exist,
      or its deployment of that name has other values.
    RuntimeError: BigQuery stored nothing, twice, and there is no reason for
      it in the tables. The call can be repeated.

  Errors of BigQuery are raised as the client's own exceptions.
  """
  if deployed_at is None:
    raise ValueError(
        "deployed_at is required: the time the change reached production, not"
        " the time it was merged"
    )
  if not _is_link(url):
    raise ValueError(
        "url must be a link that starts with https:// or http:// and names a"
        " host"
    )
  if not _is_name(deployment):
    raise ValueError("deployment must be a non-blank name")
  if agent_version is not None and not _is_name(agent_version):
    raise ValueError("agent_version must be non-blank text or None")
  now = datetime.now(timezone.utc)
  _append_event(
      client,
      now,
      issue_id=issue_id,
      event_type=EVENT_FIX,
      change_url=url,
      deployment=deployment,
      deployed_at=_past("deployed_at", deployed_at, now),
      agent_version=agent_version,
  )


def list_issues(
    client: Client, *, include_not_an_issue: bool = False
) -> tuple[ListedIssue, ...]:
  """The issues with their status, sessions and fixes, most sessions first.

  Issues marked ``not_an_issue`` are left out unless
  ``include_not_an_issue`` is true. ``agent_issues_summary`` always has them.
  Equal counts are sorted by issue ID.

  This only reads. It sends one query. If BigQuery answers that
  ``agent_issue_events`` is missing, as in a dataset whose issues are older
  than that table, it sends a second one without it: every issue is ``open``
  and has no fix. It creates no table: ``record_diagnoses`` and
  ``create_issue`` do.

  Errors of BigQuery are raised as the client's own exceptions.
  """
  if not isinstance(include_not_an_issue, bool):
    raise TypeError("include_not_an_issue must be True or False")
  parameters = [
      bigquery.ScalarQueryParameter(
          "include_not_an_issue", "BOOL", include_not_an_issue
      )
  ]
  try:
    job = _run(client, _LIST_ISSUES_SQL, parameters)
  except gcp_exceptions.NotFound as error:
    if not _is_events_table_missing(client, error):
      raise
    job = _run(client, _LIST_WITHOUT_EVENTS_SQL, parameters)
  # An issue has one row per fix, or one row without a fix.
  issues, fixes = {}, {}
  for row in job.result():
    issue_id = row["issue_id"]
    issues[issue_id] = row
    found = fixes.setdefault(issue_id, [])
    if row["deployment"] is not None:
      found.append(
          IssueFix(
              url=row["change_url"],
              deployment=row["deployment"],
              deployed_at=row["deployed_at"],
              agent_version=row["agent_version"],
          )
      )
  listed = [
      ListedIssue(
          issue_id=issue_id,
          title=row["title"],
          definition=row["definition"],
          root_agent_name=row["root_agent_name"],
          failure_category=row["failure_category"],
          rule_id=row["rule_id"],
          tool=row["tool"],
          status=row["status"],
          first_seen=row["first_seen"],
          last_seen=row["last_seen"],
          session_count=row["session_count"],
          fixes=tuple(
              sorted(
                  fixes[issue_id],
                  key=lambda fix: (fix.deployed_at, fix.deployment),
              )
          ),
          resolved_by=row["resolved_by"],
          reopened_count=row["reopened_count"],
      )
      for issue_id, row in issues.items()
  ]
  listed.sort(key=lambda issue: (-issue.session_count, issue.issue_id))
  return tuple(listed)


def check_issue(
    client: Client,
    issue_id: str,
    deployment: str,
    *,
    baseline_days: int = 28,
) -> IssueCheck:
  """Say whether an issue stopped once a fix was in production.

  It compares the sessions of ``agent_session_checks`` in the
  ``baseline_days`` before the fix was deployed with those since, and returns
  the first answer that applies:

  * ``still_happening``: a session failed with the issue after the
    deployment, by the check that counts, or its check was not recorded.
  * ``not_enough_data``: there is no earlier rate, too few sessions were
    checked since, a failed one has a check that did not finish or a diagnosis
    that was not recorded, or the checks are not the same in both periods.
  * ``stopped``: none of these.

  Only sessions of the issue's root agent count. The number needed is the
  smallest one that would all be without the issue less than 5% of the time if
  the earlier rate had not changed, and at least 20. That is not a 95% chance
  that the fix worked.

  This sends two queries and writes nothing. It does not change the issue's
  status, and creates no table: ``record_checked_sessions`` and ``record_fix``
  do.

  Args:
    client: names the project and dataset of the issue tables.
    issue_id: the ID that ``create_issue`` returned.
    deployment: the name that ``record_fix`` was given.
    baseline_days: how many days before the deployment to compare with.

  Raises:
    TypeError: ``baseline_days`` is not a whole number.
    ValueError: ``baseline_days`` is below 1 or too large, a name is blank, or
      the issue has no fix with this deployment.

  Errors of BigQuery, such as a table that does not exist, are raised as the
  client's own exceptions.
  """
  _validate_check(issue_id, deployment, baseline_days)
  issue = bigquery.ScalarQueryParameter("issue_id", "STRING", issue_id)
  found = list(
      _run(
          client,
          _FIX_SQL,
          [
              issue,
              bigquery.ScalarQueryParameter("deployment", "STRING", deployment),
          ],
      ).result()
  )
  if not found:
    raise ValueError(
        f"issue {issue_id!r} has no fix with the deployment {deployment!r};"
        " record_fix stores one"
    )
  fix = IssueFix(
      url=found[0]["change_url"],
      deployment=found[0]["deployment"],
      deployed_at=found[0]["deployed_at"],
      agent_version=found[0]["agent_version"],
  )
  try:
    baseline_start = fix.deployed_at - timedelta(days=baseline_days)
  except OverflowError as error:
    raise ValueError("baseline_days is too large") from error
  job = _run(
      client,
      _CHECK_ISSUE_SQL,
      [
          issue,
          bigquery.ScalarQueryParameter(
              "baseline_start", "TIMESTAMP", baseline_start
          ),
          bigquery.ScalarQueryParameter(
              "deployed_at", "TIMESTAMP", fix.deployed_at
          ),
      ],
  )
  rows = list(job.result())
  before, after = _issue_period(rows, "before"), _issue_period(rows, "after")
  needed = None
  if before.affected_sessions:
    needed = _sessions_needed(before.rate)
  changed = _changed_versions(rows)
  reasons = [
      reason
      for reason, applies in (
          (NO_BASELINE, needed is None),
          (
              TOO_FEW_SESSIONS,
              needed is not None and after.checked_sessions < needed,
          ),
          (CHECKS_NOT_FINISHED, after.unfinished_sessions),
          (DIAGNOSES_NOT_RECORDED, after.undiagnosed_sessions),
          (CHECKS_CHANGED, changed),
      )
      if applies
  ]
  if after.affected_sessions or after.unchecked_sessions:
    answer, reasons, changed = ANSWER_STILL_HAPPENING, [], ()
  elif reasons:
    answer = ANSWER_NOT_ENOUGH_DATA
  else:
    answer = ANSWER_STOPPED
  return IssueCheck(
      issue_id=issue_id,
      fix=fix,
      baseline_start=baseline_start,
      answer=answer,
      reasons=tuple(reasons),
      changed=changed,
      before=before,
      after=after,
      sessions_needed=needed,
  )


def update_issue_from_check(
    client: Client,
    issue_id: str,
    deployment: str,
    *,
    baseline_days: int = 28,
    apply: bool = False,
) -> IssueUpdate:
  """Close an issue that stopped, or reopen it if it fails again.

  It runs ``check_issue`` and reads the issue's status. Without
  ``apply=True`` it only says what it would do. With it, it appends at most one
  event to ``agent_issue_events``:

  * **Close:** the issue is ``open`` or ``in_progress`` and the answer is
    ``stopped``. The event is ``resolved`` by ``production_check``, and its
    reason holds the check's numbers.
  * **Reopen:** the issue is ``resolved`` and has a newer failure. The event is
    ``open``. If a check closed it, newer means since the deployment of the fix
    which that check looked at. Otherwise it means after ``decided_at``. The
    time that the session failed counts, not when that was recorded.
  * **Close again:** the issue is ``resolved`` and has a newer failure, but this
    fix was deployed later and the answer is ``stopped``. The event is
    ``resolved`` as above, so from now on newer means since this deployment.

  A check of one deployment closes an issue once. If the issue was opened again
  since, by a failure or by a person, it takes a new fix or a person to close
  it. An issue that is ``not_an_issue`` is never changed.

  Args:
    client: names the project and dataset of the issue tables.
    issue_id: the ID that ``create_issue`` returned.
    deployment: the name that ``record_fix`` was given.
    baseline_days: how many days before the deployment to compare with.
    apply: whether to write the event.

  Raises:
    TypeError: ``apply`` is not True or False, or ``baseline_days`` is not a
      whole number.
    ValueError: as in ``check_issue``.
    RuntimeError: the status changed while the issue was checked, so nothing
      was written. The call can be repeated.

  Errors of BigQuery, such as a table that does not exist, are raised as the
  client's own exceptions.
  """
  if not isinstance(apply, bool):
    raise TypeError("apply must be True or False")
  _validate_check(issue_id, deployment, baseline_days)
  # The status is read first: if it changes during the check, the insert sees
  # that it is no longer the one that this rests on.
  (current,) = _run(
      client,
      _CURRENT_STATUS_SQL,
      [
          bigquery.ScalarQueryParameter("issue_id", "STRING", issue_id),
          bigquery.ScalarQueryParameter("deployment", "STRING", deployment),
      ],
  ).result()
  check = check_issue(client, issue_id, deployment, baseline_days=baseline_days)
  status = current["status"]
  action = ACTION_NONE
  if status == ISSUE_NOT_AN_ISSUE:
    reason = MARKED_NOT_AN_ISSUE
  elif status == ISSUE_RESOLVED:
    reason = NO_NEW_FAILURE
    if current["deployed_at"] is not None:
      since = current["deployed_at"]
      closed = f"deployment {current['closed_deployment']!r}"
    else:
      # Times are kept to the microsecond, so this is the first one after it.
      since = current["decided_at"] + timedelta(microseconds=1)
      closed = "the issue was resolved"
    failed = _failed_since(client, issue_id, since)
    if (
        failed
        and check.answer == ANSWER_STOPPED
        and check.fix.deployed_at > since
        and not current["closed_before"]
    ):
      # They all failed before this fix. Without an event they would reopen the
      # issue as soon as the answer is no longer ``stopped``.
      action = ACTION_CLOSE
    elif failed:
      action = ACTION_REOPEN
      reason = f"Sessions that failed with the issue since {closed}: {failed}"
  elif check.answer != ANSWER_STOPPED:
    reason = NOT_STOPPED
  elif current["closed_before"]:
    reason = CLOSED_BEFORE
  else:
    action = ACTION_CLOSE
  if action == ACTION_CLOSE:
    reason = (
        f"{check.summary()}\nCompared with the sessions since"
        f" {_utc(check.baseline_start)}"
    )
  applied = apply and action != ACTION_NONE
  if applied:
    closing = action == ACTION_CLOSE
    now = datetime.now(timezone.utc)
    decided_at = now
    if current["decided_at"] is not None:
      # The clock of the computer that stored the last one can be ahead.
      decided_at = max(now, current["decided_at"] + timedelta(microseconds=1))
    _append_event(
        client,
        now,
        issue_id=issue_id,
        event_type=EVENT_STATUS,
        seen_event_id=current["event_id"],
        status=ISSUE_RESOLVED if closing else ISSUE_OPEN,
        reason=reason,
        decided_by=DECIDED_BY_PRODUCTION_CHECK if closing else None,
        deployment=deployment if closing else None,
        decided_at=decided_at,
    )
  return IssueUpdate(
      check=check,
      status=status,
      action=action,
      reason=reason,
      applied=applied,
  )


def rank_issues_by_outcome(
    client: Client,
    outcomes_table: str,
    outcome: str,
    start: datetime,
    end: datetime,
) -> OutcomeRanking:
  """Rank issues by the sessions in which a business result was observed.

  ``outcomes_table`` is the caller's table or view, with the columns
  ``session_id``, ``user_id``, ``root_agent_name``, ``outcome``,
  ``happened``, ``occurred_at``, ``outcome_id`` and ``basis``. A session
  without a row is unknown. See ``docs/failure_diagnosis.md``.

  The period selects sessions by the time they failed. Their outcomes count
  whenever they happened, so a result that arrives later changes the ranking
  of an earlier period. Equal counts are sorted by issue ID. Issues without
  a failed session in the period are not listed.

  Issues marked ``not_an_issue`` are ranked too.

  This sends one query and writes nothing. It does not create the issue
  tables either: ``record_diagnoses`` and ``create_issue`` do.

  Args:
    client: names the project and dataset of the issue tables.
    outcomes_table: ``table``, ``dataset.table`` or
      ``project.dataset.table``. The client fills in what is left out.
    outcome: the outcome to count, for example ``order_lost``.
    start: the first moment of the period, with a time zone.
    end: the first moment after it, with a time zone.

  Raises:
    TypeError: ``start`` or ``end`` is not a datetime.
    ValueError: a table name or ``outcome`` is not usable, a time has no time
      zone, or ``start`` is not before ``end``.

  Errors of the query itself, such as a table that does not exist, are raised
  as the client's own exceptions.
  """
  if not _is_name(outcome):
    raise ValueError("outcome must be a non-blank name")
  for name, value in (("start", start), ("end", end)):
    if not isinstance(value, datetime):
      raise TypeError(f"{name} must be a datetime")
    if value.utcoffset() is None:
      raise ValueError(f"{name} must have a time zone")
  # Two times of one zone are compared by the clock on the wall, which runs
  # through one hour twice when summer time ends.
  if start.astimezone(timezone.utc) >= end.astimezone(timezone.utc):
    raise ValueError("start must be before end")
  job = _run(
      client,
      _OUTCOMES_SQL,
      [
          bigquery.ScalarQueryParameter("outcome", "STRING", outcome),
          bigquery.ScalarQueryParameter("period_start", "TIMESTAMP", start),
          bigquery.ScalarQueryParameter("period_end", "TIMESTAMP", end),
      ],
      outcomes=_outcomes_path(client, outcomes_table),
  )
  found = list(job.result())
  issues = [
      IssueOutcome(
          issue_id=row["issue_id"],
          title=row["title"],
          affected_sessions=row["affected_sessions"],
          known_sessions=row["known_sessions"],
          observed_sessions=(
              row["observed_sessions"] if row["known_sessions"] else None
          ),
          projected_sessions=(
              row["projected_sessions"] if row["forecast_sessions"] else None
          ),
          unclear_rows=row["issue_unclear_rows"],
      )
      for row in found
  ]
  issues.sort(
      key=lambda issue: (
          issue.observed_sessions is None,
          -(issue.observed_sessions or 0),
          issue.issue_id,
      )
  )
  return OutcomeRanking(
      outcome=outcome,
      start=start,
      end=end,
      issues=tuple(issues),
      # Every row has the same totals. Without an affected session there is
      # nothing that a row could have been left out of.
      rejected_rows=found[0]["rejected_rows"] if found else 0,
      unclear_rows=found[0]["unclear_rows"] if found else 0,
  )


def _issue_period(
    rows: Sequence[Mapping[str, Any]], period: str
) -> IssuePeriod:
  counts = {}
  for row in rows:
    if row["period"] == period:
      counts[row["kind"]] = counts.get(row["kind"], 0) + row["session_count"]
  affected = counts.get("affected", 0)
  return IssuePeriod(
      checked_sessions=affected + counts.get("other", 0),
      affected_sessions=affected,
      unclear_sessions=counts.get("unclear", 0),
      unfinished_sessions=counts.get("not_finished", 0),
      undiagnosed_sessions=counts.get("not_diagnosed", 0),
      excluded_sessions=counts.get("excluded", 0),
      unchecked_sessions=counts.get("not_checked", 0),
  )


def _validate_check(issue_id: Any, deployment: Any, baseline_days: Any) -> None:
  if not _is_name(issue_id):
    raise ValueError("issue_id must be the ID that create_issue returned")
  if not _is_name(deployment):
    raise ValueError("deployment must be a non-blank name")
  if type(baseline_days) is not int:
    raise TypeError("baseline_days must be a whole number")
  if baseline_days < 1:
    raise ValueError("baseline_days must be at least 1")


def _failed_since(client: Client, issue_id: str, since: datetime) -> int:
  """How many sessions failed with the issue from ``since`` on.

  These are the sessions for which ``check_issue`` says ``still_happening``.
  """
  job = _run(
      client,
      _CHECK_ISSUE_SQL,
      [
          bigquery.ScalarQueryParameter("issue_id", "STRING", issue_id),
          bigquery.ScalarQueryParameter("baseline_start", "TIMESTAMP", since),
          bigquery.ScalarQueryParameter("deployed_at", "TIMESTAMP", since),
      ],
  )
  after = _issue_period(list(job.result()), "after")
  return after.affected_sessions + after.unchecked_sessions


def _sessions_needed(rate: float) -> int:
  """The smallest n for which ``(1 - rate) ** n`` is below ``_CHANCE``."""
  if rate == 1:
    return _MIN_SESSIONS
  return max(_MIN_SESSIONS, math.ceil(math.log(_CHANCE) / math.log1p(-rate)))


def _changed_versions(rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
  """The version columns that differ between checks that finished.

  Every check has its rules and SDK version, so there a missing one differs
  from a named one. The other two come from a diagnosis, and a session that
  passed has none.

  A finished check counts here even if a newer diagnosis keeps its session out
  of the rates.
  """
  finished = [r for r in rows if r["check_finished"]]
  changed = []
  for name in _CHECK_VERSIONS:
    values = {row[name] for row in finished}
    if name in ("taxonomy_version", "judge_id"):
      values.discard(None)
    if len(values) > 1:
      changed.append(name)
  return tuple(changed)


def issues_after_fix(
    client: Client,
    issue_id: str,
    deployment: str,
    window_days: float = 7,
    *,
    min_sessions: int = 20,
    min_increase: float = 1,
) -> IssuesAfterFix:
  """Compare every issue of an agent before and after a fix of one of them.

  The two periods have the same length and meet at the fix's ``deployed_at``.
  A session is in the period in which it ended. See
  ``docs/failure_diagnosis.md``.

  A rate is the share of an issue's sessions among those with the result
  ``passed`` or ``failed_clear`` in ``agent_session_checks``. The other issues
  get the first mark that applies:

  * ``not_enough_data``: a period has fewer than ``min_sessions`` of them
  * ``new``: it affects sessions after the deployment, and none of its known
    sessions ended before it
  * ``worse``: its rate rose by at least ``min_increase`` percentage points
  * ``not_worse``: everything else

  This sends the queries of ``list_issues`` and one more, and writes nothing.

  Args:
    client: names the project and dataset of the issue tables.
    issue_id: the fixed issue.
    deployment: the name that ``record_fix`` was given.
    window_days: the length of each period. If less time has passed since the
      deployment, both have that length.
    min_sessions: see ``not_enough_data``.
    min_increase: see ``worse``.

  Raises:
    ValueError: the issue does not exist or has no fix with this deployment,
      an ID or name is blank, or a number is not finite and above 0.
      ``min_sessions`` must be whole.
    google.api_core.exceptions.NotFound: ``agent_session_checks`` does not
      exist, because no checks were recorded. ``record_checked_sessions``
      creates it.

  Errors of BigQuery are raised as the client's own exceptions.
  """
  if not _is_name(issue_id):
    raise ValueError("issue_id must be the ID that create_issue returned")
  if not _is_name(deployment):
    raise ValueError("deployment must be a non-blank name")
  for name, value, kinds in (
      ("window_days", window_days, (int, float)),
      ("min_sessions", min_sessions, int),
      ("min_increase", min_increase, (int, float)),
  ):
    if (
        isinstance(value, bool)
        or not isinstance(value, kinds)
        or not 0 < value < math.inf
    ):
      kind = "whole" if kinds is int else "finite"
      raise ValueError(f"{name} must be a {kind} number above 0")
  # A longer window than timedelta can hold is cut to the time that has passed.
  window = timedelta(days=min(window_days, timedelta.max.days))
  listed = {
      issue.issue_id: issue
      for issue in list_issues(client, include_not_an_issue=True)
  }
  if issue_id not in listed:
    raise ValueError(
        f"issue {issue_id!r} does not exist; pass the ID that create_issue"
        " returned"
    )
  fixes = {fix.deployment: fix for fix in listed[issue_id].fixes}
  if deployment not in fixes:
    raise ValueError(
        f"issue {issue_id} has no fix with the deployment {deployment!r};"
        " record it with record_fix"
    )
  deployed_at = fixes[deployment].deployed_at
  # The clock that recorded the fix can be ahead of this one.
  elapsed = max(datetime.now(timezone.utc) - deployed_at, timedelta(0))
  length = min(window, elapsed)
  start, end = deployed_at - length, deployed_at + length
  job = _run(
      client,
      _AFTER_FIX_SQL,
      [
          bigquery.ScalarQueryParameter(
              "root_agent_name", "STRING", listed[issue_id].root_agent_name
          ),
          bigquery.ScalarQueryParameter("period_start", "TIMESTAMP", start),
          bigquery.ScalarQueryParameter(
              "deployed_at", "TIMESTAMP", deployed_at
          ),
          bigquery.ScalarQueryParameter("period_end", "TIMESTAMP", end),
      ],
  )
  rows = list(job.result())
  # Every row has the same totals and versions, and the fixed issue has a row.
  totals = rows[0]
  before, after = (
      CheckedPeriod(
          start=first,
          end=last,
          checked_sessions=totals[f"checked_{side}"],
          # A session is in at most one issue.
          unmatched_sessions=totals[f"failed_clear_{side}"]
          - sum(row[f"affected_{side}"] for row in rows),
          unclear_sessions=totals[f"unclear_{side}"],
          excluded_sessions=totals[f"excluded_{side}"],
          not_finished_sessions=totals[f"not_finished_{side}"],
      )
      for side, first, last in (
          ("before", start, deployed_at),
          ("after", deployed_at, end),
      )
  )
  changed = tuple(name for name in _CHECK_VERSIONS if totals[name] > 1)
  enough = min(before.checked_sessions, after.checked_sessions) >= min_sessions
  fixed, others = None, []
  for row in rows:
    # Exact: in floats, equal changes can differ and be sorted by that. Only
    # the results are made floats, because a limit such as 0.8 is one too.
    rates = [
        Fraction(100 * affected, period.checked_sessions)
        if period.checked_sessions
        else None
        for affected, period in (
            (row["affected_before"], before),
            (row["affected_after"], after),
        )
    ]
    change = None if None in rates else rates[1] - rates[0]
    rate_before, rate_after, points = (
        None if x is None else float(x) for x in (*rates, change)
    )
    if row["issue_id"] == issue_id or changed:
      mark = None
    elif not enough:
      mark = MARK_NOT_ENOUGH_DATA
    elif row["affected_after"] and row["is_new"]:
      mark = MARK_NEW
    elif points >= min_increase:
      mark = MARK_WORSE
    else:
      mark = MARK_NOT_WORSE
    issue = IssueChange(
        issue_id=row["issue_id"],
        title=row["title"],
        affected_before=row["affected_before"],
        affected_after=row["affected_after"],
        prior_failure_sessions=row["prior_failure_sessions"],
        rate_before=rate_before,
        rate_after=rate_after,
        change=points,
        mark=mark,
    )
    if issue.issue_id == issue_id:
      fixed = issue
    else:
      others.append((-(change or 0), issue.issue_id, issue))
  return IssuesAfterFix(
      deployment=deployment,
      before=before,
      after=after,
      fixed=fixed,
      others=tuple(issue for *_, issue in sorted(others)),
      changed_versions=changed,
      min_sessions=min_sessions,
  )


def _append_event(
    client: Client,
    now: datetime,
    *,
    issue_id: str,
    event_type: str,
    decided_at: Optional[datetime] = None,
    deployed_at: Optional[datetime] = None,
    seen_event_id: Optional[str] = None,
    **texts: Optional[str],
) -> None:
  """Store one event, unless it is stored already.

  With ``seen_event_id`` it is stored only if that is still the status event
  that counts, or if there is still none for an empty one.

  Two calls at the same moment can each store a row. The queries that read
  events count them once.
  """
  if not _is_name(issue_id):
    raise ValueError("issue_id must be the ID that create_issue returned")
  strings = {
      "issue_id": issue_id,
      "event_type": event_type,
      **{
          name: texts.get(name)
          for name in (
              "status",
              "reason",
              "decided_by",
              "person_name",
              "change_url",
              "deployment",
              "agent_version",
          )
      },
  }
  times = {"decided_at": decided_at, "deployed_at": deployed_at}
  # The time the row is written is not part of the event, so a repeated call
  # has the same ID.
  event_id = _hash(
      {**strings, **{name: time and _utc(time) for name, time in times.items()}}
  )
  parameters = [
      bigquery.ScalarQueryParameter(name, "STRING", value)
      for name, value in {"event_id": event_id, **strings}.items()
  ] + [
      bigquery.ScalarQueryParameter(name, "TIMESTAMP", value)
      for name, value in {**times, "created_at": now}.items()
  ]
  _create_objects(client, _ISSUE_OBJECTS)
  _warn_of_old_summary(client)
  asked = [
      bigquery.ScalarQueryParameter("event_id", "STRING", event_id),
      bigquery.ScalarQueryParameter("issue_id", "STRING", issue_id),
      bigquery.ScalarQueryParameter(
          "deployment", "STRING", strings["deployment"]
      ),
  ]
  insert = _INSERT_EVENT_SQL
  if seen_event_id is not None:
    insert = _INSERT_DECISION_SQL
    parameters.append(
        bigquery.ScalarQueryParameter("seen_event_id", "STRING", seen_event_id)
    )
  # create_issue can store the issue between the two statements. Nothing then
  # speaks against the event any more, so it is inserted once more.
  for _ in range(2):
    job = _run(client, insert, parameters)
    # None says nothing about the row, so the tables are asked, as for 0.
    if job.num_dml_affected_rows:
      return
    (stored,) = _run(client, _STORED_SQL, asked).result()
    if not stored["issue_rows"]:
      raise ValueError(
          f"issue {issue_id!r} does not exist; pass the ID that create_issue"
          " returned"
      )
    if stored["event_rows"]:
      logger.info("Event %s is stored; it is not added again.", event_id)
      return
    if event_type == EVENT_FIX and stored["deployment_rows"]:
      raise ValueError(
          f"issue {issue_id} already has another fix with the deployment"
          f" {strings['deployment']!r}; give this one a name of its own"
      )
    if seen_event_id is not None:
      raise RuntimeError(
          f"the status of issue {issue_id} changed while it was checked, so"
          " nothing was written; repeat the call"
      )
  raise RuntimeError(
      f"BigQuery did not store the {event_type} event of issue {issue_id};"
      " repeat the call with the same values"
  )


def _is_events_table_missing(
    client: Client, error: gcp_exceptions.NotFound
) -> bool:
  """Whether the error names this dataset's events table as the missing one.

  BigQuery writes ``Table project:dataset.table was not found``. The name
  alone is not enough: a project or a dataset can contain it, and some
  versions of the client add the whole query to the message.
  """
  project, dataset = re.escape(client.project_id), re.escape(client.dataset_id)
  table = rf"{project}[:.]{dataset}\.{EVENTS_TABLE}"
  return bool(re.search(rf"\bTable {table} was not found\b", str(error)))


def _warn_of_old_summary(client: Client) -> None:
  """Say so when an earlier version created the view without a column.

  The view is not replaced, because its definition may have been edited. The
  event does not depend on the view, so a failed look at it is only logged.
  """
  view = f"{client.project_id}.{client.dataset_id}.{SUMMARY_VIEW}"
  try:
    columns = {field.name for field in client.bq_client.get_table(view).schema}
  except gcp_exceptions.GoogleAPIError as error:
    logger.warning(
        "Could not check the columns of the view %s: %s", view, error
    )
    return
  missing = [
      name
      for name in ("status", "resolved_by", "reopened_count")
      if name not in columns
  ]
  if missing:
    logger.warning(
        "The view %s was created by an earlier version and does not have: %s."
        " Drop it, and the next call creates the new one; a view holds no rows."
        " list_issues shows the values either way.",
        view,
        ", ".join(missing),
    )


def _outcomes_path(client: Client, table: str) -> str:
  """The checked path of the caller's table."""
  # A domain-scoped project has dots of its own, so split from the right.
  parts = table.rsplit(".", 2) if isinstance(table, str) else [table]
  project, dataset, name = [client.project_id, client.dataset_id][
      : 3 - len(parts)
  ] + parts
  _validate_project_id(project)
  _validate_dataset_id(dataset)
  _validate_table_name(name, "outcomes_table")
  return f"{project}.{dataset}.{name}"


def _append_rows(
    client: Client,
    objects: Sequence[str],
    table_name: str,
    rows: Sequence[Mapping[str, Any]],
    id_name: str,
    time_name: str,
) -> None:
  """Create what is missing, then insert the rows in batches.

  Two rows of one session with the same time are refused before that.
  """
  if len({(row["identity_key"], row[time_name]) for row in rows}) < len(rows):
    raise ValueError(
        f"one session is given twice with the same time; set {time_name} so"
        " that the newest one is known"
    )
  if not rows:
    return
  _create_objects(client, objects)
  table = f"{client.project_id}.{client.dataset_id}.{table_name}"
  for start, batch in _insert_batches(rows, id_name):
    errors = client.bq_client.insert_rows_json(
        table, batch, row_ids=[row[id_name] for row in batch]
    )
    if errors:
      raise RuntimeError(
          f"insert into {table} failed after {start} of {len(rows)} rows:"
          f" {errors!r}"
      )


def _insert_batches(
    rows: Sequence[Mapping[str, Any]], id_name: str
) -> Iterator[tuple[int, Sequence[Mapping[str, Any]]]]:
  """Split rows by number and size; yield each batch and its first index.

  A row over the size limit is sent alone, so that BigQuery decides on it.
  """
  start = size = 0
  for index, row in enumerate(rows):
    # What the client sends for one row, and the separator after it.
    sent = {"json": row, "insertId": row[id_name]}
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


def _create_objects(client: Client, statements: Sequence[str]) -> None:
  """Create the tables and the view that do not exist yet."""
  for sql in statements:
    _run(client, sql)


def _run(
    client: Client,
    template: str,
    parameters: Sequence[bigquery.ScalarQueryParameter] = (),
    **checked_names: str,
) -> Any:
  """Run one statement, after checking both names it formats in.

  Any other name must have been checked by the caller.
  """
  _validate_project_id(client.project_id)
  _validate_dataset_id(client.dataset_id)
  job = client.bq_client.query(
      template.format(
          project=client.project_id,
          dataset=client.dataset_id,
          **checked_names,
      ),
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


def _is_link(value: Any) -> bool:
  if not _is_name(value) or not value.startswith(("https://", "http://")):
    return False
  try:
    host = urlsplit(value).hostname
  except ValueError:  # As for a bracket that is not closed.
    return False
  # urlsplit drops a tab or a line break, so the text itself is looked at.
  authority = re.split(r"[/?#]", value.split("://", 1)[1], maxsplit=1)[0]
  return bool(host) and not re.search(r"\s", authority)


def _issue_id(fields: MatchingFields) -> str:
  return _hash(list(dataclasses.astuple(fields)))


def _session_facts(session: DiagnosedSession | CheckedSession) -> SessionFacts:
  """The facts of the rows, once they are known to be the session's own."""
  diagnosis = session.diagnosis
  identity, scope = session.identity, session.scope
  if type(identity) is not TraceIdentity or type(scope) is not TraceScope:
    raise TypeError(
        "identity and scope must be the resolved trace's TraceIdentity and"
        " TraceScope"
    )
  if diagnosis is not None and diagnosis.session_id != identity.session_id:
    raise ValueError("diagnosis and identity must name one session")
  # Checked on the rows as given: collect_session_facts drops repeated event
  # IDs, and with them a row of someone else.
  _check_rows(session.session_events, identity, scope)
  return collect_session_facts(session.session_events)


def _identity_columns(
    session: DiagnosedSession | CheckedSession, facts: SessionFacts
) -> dict[str, Any]:
  """The columns that say which session a row is about."""
  identity, scope = session.identity, session.scope
  app_names = [
      name
      for span in facts.spans
      if isinstance(adk := span.attributes.get("adk"), Mapping)
      and (name := _usable_text(adk.get("app_name")))
  ]
  return {
      "identity_key": _categorical_identity_key(identity, scope),
      "session_id": identity.session_id,
      "user_id": identity.user_id,
      "root_agent_name": identity.root_agent_name,
      "app_name": app_names[-1] if app_names else None,
      "experiment_id": scope.experiment_id,
      "scope_key": scope.scope_signature,
  }


def _time_or_now(name: str, value: Any, now: datetime) -> str:
  if value is None:
    return _utc(now)
  if not isinstance(value, datetime):
    raise TypeError(f"{name} must be a datetime or None")
  if value.utcoffset() is None:
    raise ValueError(f"{name} must have a time zone")
  return _utc(value)


def _past(name: str, value: Any, now: datetime) -> datetime:
  """The time in UTC. One in the future would outrank every later event."""
  if not isinstance(value, datetime):
    raise TypeError(f"{name} must be a datetime")
  if value.utcoffset() is None:
    raise ValueError(f"{name} must have a time zone")
  value = _in_utc(value)
  if value > now:
    raise ValueError(f"{name} must not be in the future")
  return value


def _evidence_row(
    session: DiagnosedSession, now: datetime
) -> tuple[dict[str, Any], RecordedDiagnosis]:
  diagnosis, identity = session.diagnosis, session.identity
  if not isinstance(session.context_applied, bool):
    raise TypeError("context_applied must be True or False")
  diagnosed_at = _time_or_now("diagnosed_at", session.diagnosed_at, now)
  facts = _session_facts(session)
  match = _match(diagnosis, identity, facts)
  session_time = _session_time(facts)
  engine = diagnosis.engine
  judge = diagnosis.judge
  label = judge.label if judge is not None else None
  fields = None
  if match.status == MATCH_MATCHABLE:
    fields = MatchingFields(
        identity.root_agent_name,
        diagnosis.failure_category,
        engine.rule_id,
        match.tool,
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
  row = {
      **_identity_columns(session, facts),
      "session_time": _utc(session_time) if session_time else None,
      "failure_time": _utc(_failure_time(facts, match.anchor)),
      "diagnosed_at": diagnosed_at,
      "outcome": diagnosis.outcome,
      "accepted": diagnosis.accepted,
      "anchors_agree": diagnosis.anchors_agree,
      "match_status": match.status,
      "match_reason": match.reason,
      "failure_category": diagnosis.failure_category,
      "rule_id": engine.rule_id if engine is not None else None,
      "tool_status": match.tool_status,
      "tool": match.tool,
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
  return row, RecordedDiagnosis(
      row["identity_key"], match.status, match.reason, fields
  )


def _check_row(session: CheckedSession, now: datetime) -> dict[str, Any]:
  diagnosis = session.diagnosis
  if not isinstance(session.failed, bool):
    raise TypeError("failed must be True or False")
  if diagnosis is not None and not session.failed:
    raise ValueError("a session that did not fail has no diagnosis")
  for name in ("agent_version", "rules_version"):
    value = getattr(session, name)
    if value is not None and not _is_name(value):
      raise ValueError(f"{name} must be non-blank text or None")
  checked_at = _time_or_now("checked_at", session.checked_at, now)
  facts = _session_facts(session)
  judge = diagnosis.judge if diagnosis is not None else None
  if not session.failed:
    result = RESULT_PASSED
  elif judge is None or judge.status not in _FINISHED_STATUSES:
    result = RESULT_NOT_FINISHED
  else:
    result = _MATCH_RESULTS[_match(diagnosis, session.identity, facts).status]
  session_time = _session_time(facts)
  row = {
      **_identity_columns(session, facts),
      "session_time": _utc(session_time) if session_time else None,
      "checked_at": checked_at,
      "result": result,
      # The judge's reason stays out: it can hold text of the session.
      "judge_status": judge.status if judge is not None else None,
      "agent_version": session.agent_version,
      "taxonomy_version": (
          diagnosis.taxonomy_version if diagnosis is not None else None
      ),
      "rules_version": session.rules_version,
      "judge_id": judge.judge_id if judge is not None else None,
      "sdk_version": _SDK_VERSION,
  }
  row["check_id"] = _hash(row)
  row["created_at"] = _utc(now)
  return row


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


@dataclasses.dataclass(frozen=True)
class _Match:
  """Whether a diagnosis can match an issue, and the step it blames."""

  status: str
  reason: Optional[str]
  tool_status: Optional[str]
  tool: Optional[str]
  anchor: Optional[int]


def _match(
    diagnosis: SessionDiagnosis, identity: TraceIdentity, facts: SessionFacts
) -> _Match:
  tool_status, tool, anchor = None, None, None
  if diagnosis.accepted and diagnosis.anchors_agree is True:
    tool_status, tool, anchor = _find_tool(diagnosis, facts)
  status, reason = _match_status(diagnosis, identity, tool_status)
  return _Match(status, reason, tool_status, tool, anchor)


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


def _session_time(facts: SessionFacts) -> Optional[datetime]:
  """The time of the session's last row, or None when no row has one."""
  times = [_parse_timestamp(row.get("timestamp")) for row in facts.rows]
  return max((time for time in times if time is not None), default=None)


def _in_utc(value: datetime) -> datetime:
  """The time in UTC, to the microsecond, as BigQuery keeps it.

  A pandas ``Timestamp`` is a datetime that can also hold nanoseconds.
  """
  value = value.astimezone(timezone.utc)
  return datetime.combine(value.date(), value.time(), timezone.utc)


def _utc(value: datetime) -> str:
  return _in_utc(value).isoformat()
