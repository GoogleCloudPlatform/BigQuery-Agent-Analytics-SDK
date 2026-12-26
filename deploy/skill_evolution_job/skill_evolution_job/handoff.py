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

"""``handoff.json``: the failures a skill edit can't fix.

The bottleneck classifier puts some failures down to a tool or to the
architecture. This file names those sessions for the person who can fix
them. Its status is ``found``, ``none_found`` or ``skipped``, so "the
classifier did not run" never reads as "there was nothing to find".

The evidence is model text about real conversations. It goes into the
file only, never into the logs, a tool's answer or GitHub.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextlib import suppress
from contextvars import ContextVar
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

FILE_NAME = "handoff.json"

FOUND = "found"
NONE_FOUND = "none_found"
SKIPPED = "skipped"

TARGET_SET = "a target agent was set, so the classifier was not used"
NOT_RUN = "the classifier did not run"

# The identity and scope fields scripts/quality_report.py writes on each
# session. Two users can share a session_id, so it never stands alone.
_SESSION_FIELDS = (
    "session_id",
    "user_id",
    "root_agent_name",
    "experiment_id",
    "custom_labels",
    "scope_signature",
)

_SHA256 = re.compile(r"[0-9a-f]{64}")

# Per asyncio context, so concurrent runs keep their own folder.
_job_run_dir: ContextVar[str | None] = ContextVar("job_run_dir", default=None)


@contextmanager
def job_run_dir(run_dir: str):
  """Write to ``run_dir`` for one job run, whatever folder a tool is given.

  The orchestrating agent may leave the folder out or pass another one.
  """
  token = _job_run_dir.set(run_dir)
  try:
    yield
  finally:
    _job_run_dir.reset(token)


def _report_ref(report_key: str | None) -> dict:
  """Report name and digest from a ``tools._report_cache_key`` key."""
  path, separator, digest = (report_key or "").rpartition("#")
  if not separator or not _SHA256.fullmatch(digest):
    # The report was not readable: the key is its path.
    path, digest = report_key or "", None
  return {
      "report": os.path.basename(path) or None,
      "report_sha256": digest,
  }


def _identity(session: dict) -> dict:
  """The identity fields this report has; older reports lack some."""
  return {key: session[key] for key in _SESSION_FIELDS if key in session}


def skipped(reason: str, report_key: str | None = None) -> dict:
  """Content for a report without a classification. Counts are unknown."""
  return {
      "status": SKIPPED,
      "reason": reason,
      **_report_ref(report_key),
      "total_failures": None,
      "classified_failures": None,
      "failures": [],
      "unreadable_replies": [],
  }


def from_result(result, report_key: str | None = None) -> dict:
  """Content for a ``BottleneckResult``, in the report's session order."""

  def in_report_order(entries):
    return sorted(entries, key=lambda entry: entry["position"])

  failures = []
  for entry in in_report_order(
      result.tool_failures + result.architecture_failures
  ):
    reply = entry["classification"]
    failures.append(
        {
            **_identity(entry["session"]),
            "failure_type": reply["classification"],
            "evidence": reply.get("evidence"),
            "confidence": reply.get("confidence"),
        }
    )

  classified = (
      result.routing_failures
      + result.skill_failures
      + result.tool_failures
      + result.architecture_failures
  )
  # An unreadable reply is counted as a skill failure, so name it here: it
  # could have been a tool or architecture failure.
  unreadable = [
      _identity(entry["session"])
      for entry in in_report_order(classified)
      if not entry["readable"]
  ]

  status = FOUND if failures else NONE_FOUND
  reason = None
  if unreadable:
    reason = (
        f"{len(unreadable)} of {len(classified)} classifier replies could"
        " not be read"
    )
    if not failures and len(unreadable) == len(classified):
      status = SKIPPED
  return {
      "status": status,
      "reason": reason,
      **_report_ref(report_key),
      "total_failures": result.total_failures,
      "classified_failures": len(classified),
      "failures": failures,
      "unreadable_replies": unreadable,
  }


def _keep_earlier(path: str, content: dict) -> None:
  """Rename the file of an earlier classification instead of losing it.

  A second round classifies a new report into the same run folder.
  """
  try:
    with open(path, encoding="utf-8") as f:
      earlier = json.load(f)
  except (OSError, ValueError):
    return
  if not isinstance(earlier, dict) or earlier == content:
    return
  if earlier.get("classified_failures") is None:
    return  # Never classified, so it names no session.
  # The digest becomes a file name, so don't trust what is on disk.
  digest = str(earlier.get("report_sha256"))
  name = digest[:12] if _SHA256.fullmatch(digest) else "earlier"
  os.replace(path, os.path.join(os.path.dirname(path), f"handoff_{name}.json"))


def read(run_dir: str) -> bytes | None:
  """The file's bytes, or None when there is no readable file."""
  try:
    with open(os.path.join(run_dir, FILE_NAME), "rb") as f:
      return f.read()
  except OSError:
    return None


def write(run_dir: str | None, content: dict) -> str | None:
  """Write ``handoff.json``. The only place that does.

  Returns its path, or None when there is no run folder or the write
  failed. Neither stops the job.
  """
  folder = _job_run_dir.get() or run_dir
  if not folder:
    logger.warning("No run folder given, so %s was not written", FILE_NAME)
    return None
  path = os.path.join(folder, FILE_NAME)
  staged = f"{path}.tmp"
  try:
    os.makedirs(folder, exist_ok=True)
    # Write the new file in full before touching the earlier one.
    with open(staged, "w", encoding="utf-8") as f:
      json.dump(content, f, indent=2, allow_nan=False)
    _keep_earlier(path, content)
    os.replace(staged, path)
  except (OSError, TypeError, ValueError) as e:
    logger.error("Could not write %s: %s", path, e)
    with suppress(OSError):
      os.unlink(staged)  # Or it would be uploaded with the run folder.
    return None
  logger.info(
      "Saved %s: %s, %d failure(s)",
      path,
      content["status"],
      len(content["failures"]),
  )
  return path
