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

"""Shared fail-closed BigQuery table ownership and Unicode category guards."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
import unicodedata

DEMO_OWNERSHIP_LABEL_KEY = "bqaa_demo"
DEMO_OWNERSHIP_LABEL_VALUE = "combined_cuj_trace_search"
MAX_BQ_TABLE_ID_UTF8_BYTES = 1024
PROJECT_ID_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
DATASET_ID_RE = re.compile(r"\A[A-Za-z0-9_]{1,1024}\Z")
ALLOWED_TABLE_ID_CATEGORIES: frozenset[str] = frozenset(
    {
        "Lu",
        "Ll",
        "Lt",
        "Lm",
        "Lo",
        "Mn",
        "Mc",
        "Me",
        "Nd",
        "Nl",
        "No",
        "Pc",
        "Pd",
        "Zs",
    }
)
FALLBACK_FAIL_CLOSED_CATEGORIES: frozenset[str] = frozenset(
    {"Cc", "Cf", "Cn", "Co", "Cs", "Zs"}
)
_FALLBACK_SAFE_SUPPLEMENTARY_CATEGORY_PREFIXES: tuple[str, ...] = (
    "L",
    "N",
    "P",
    "S",
)


def is_safe_fallback_supplementary_codepoint(codepoint: int) -> bool:
  """Returns True if a supplementary code point has an L/N/P/S category."""
  return (
      isinstance(codepoint, int)
      and not isinstance(codepoint, bool)
      and 0x10000 <= codepoint <= 0x10FFFF
      and unicodedata.category(chr(codepoint)).startswith(
          _FALLBACK_SAFE_SUPPLEMENTARY_CATEGORY_PREFIXES
      )
  )


def has_disallowed_fallback_non_ascii_char(text: str) -> bool:
  """Returns True if ``text`` has a non-ASCII char that must fail closed.

  Ordinary combining marks and Unicode line/paragraph separators (Zl/Zp) stay
  allowed; Cc/Cf/Cn/Co/Cs/Zs characters and supplementary variation selectors
  (U+E0100..U+E01EF) fail closed.
  """
  if text.isascii():
    return False
  return any(
      unicodedata.category(ch) in FALLBACK_FAIL_CLOSED_CATEGORIES
      or 0xE0100 <= ord(ch) <= 0xE01EF
      for ch in set(text)
      if ord(ch) >= 0x80
  )


def is_valid_bq_table_id(table_id: Any) -> bool:
  """Returns True if table_id conforms to BigQuery table naming rules."""
  if (
      not isinstance(table_id, str)
      or len(table_id) > MAX_BQ_TABLE_ID_UTF8_BYTES
  ):
    return False
  try:
    encoded = table_id.encode("utf-8")
  except UnicodeEncodeError:
    return False
  if (
      not 1 <= len(encoded) <= MAX_BQ_TABLE_ID_UTF8_BYTES
      or not table_id.strip()
  ):
    return False
  return all(
      unicodedata.category(ch) in ALLOWED_TABLE_ID_CATEGORIES for ch in table_id
  )


def validate_bq_identifiers(
    project_id: str, dataset_id: str, table_id: str
) -> None:
  """Validates BigQuery project, dataset, and table identifiers."""
  if not isinstance(project_id, str) or not PROJECT_ID_RE.fullmatch(project_id):
    raise ValueError(f"Invalid BigQuery project_id: {project_id!r}")
  if not isinstance(dataset_id, str) or not DATASET_ID_RE.fullmatch(dataset_id):
    raise ValueError(f"Invalid BigQuery dataset_id: {dataset_id!r}")
  if not is_valid_bq_table_id(table_id):
    raise ValueError(f"Invalid BigQuery table_id: {table_id!r}")


def _extract_http_status_codes(exc: Exception) -> list[int]:
  """Collects integer HTTP status codes from response and exception attrs."""
  codes: list[int] = []
  response = getattr(exc, "response", None)
  if response is not None:
    for attr in ("status_code", "status", "code"):
      val = getattr(response, attr, None)
      if isinstance(val, int) and not isinstance(val, bool):
        codes.append(val)
  for attr in ("status_code", "code"):
    val = getattr(exc, attr, None)
    if isinstance(val, int) and not isinstance(val, bool):
      codes.append(val)
  return codes


def _extract_http_status_code(exc: Exception) -> int | None:
  """Returns an integer HTTP status code from ``exc`` if present."""
  codes = _extract_http_status_codes(exc)
  return codes[0] if codes else None


def _is_bq_not_found_error(exc: Exception) -> bool:
  """Returns True only for a confirmed BigQuery 404 NotFound error."""
  codes = _extract_http_status_codes(exc)
  if codes:
    return all(code == 404 for code in codes)
  try:
    from google.api_core.exceptions import NotFound  # noqa: PLC0415

    if isinstance(exc, NotFound):
      return True
  except ImportError:
    pass
  return type(exc).__name__ == "NotFound"


def _is_bq_conflict_error(exc: Exception) -> bool:
  """Returns True only for a confirmed BigQuery 409 Conflict error."""
  codes = _extract_http_status_codes(exc)
  if codes:
    return all(code == 409 for code in codes)
  try:
    from google.api_core.exceptions import Conflict  # noqa: PLC0415

    if isinstance(exc, Conflict):
      return True
  except ImportError:
    pass
  return type(exc).__name__ == "Conflict"


def ensure_demo_table_created_with_label(
    bq_client: Any,
    table_obj: Any,
    project_id: str,
    dataset_id: str,
    table_name: str,
) -> bool:
  """Atomically creates a BigQuery table with the demo ownership label.

  On a 409 Conflict during ``create_table(..., exists_ok=False)``, immediately
  verifies ownership of the existing table via
  ``assert_demo_table_ownership_or_absent`` and fails closed if unowned.
  """
  existing_labels = getattr(table_obj, "labels", None)
  labels = dict(existing_labels) if isinstance(existing_labels, Mapping) else {}
  labels[DEMO_OWNERSHIP_LABEL_KEY] = DEMO_OWNERSHIP_LABEL_VALUE
  table_obj.labels = labels
  try:
    bq_client.create_table(table_obj, exists_ok=False)
    return True
  except Exception as exc:
    if _is_bq_conflict_error(exc):
      owned = assert_demo_table_ownership_or_absent(
          bq_client, project_id, dataset_id, table_name
      )
      if not owned:
        raise RuntimeError(
            f"Refusing to modify table `{project_id}.{dataset_id}.{table_name}`:"
            " concurrent create conflict against absent or unowned table."
        ) from exc
      return True
    raise


def assert_demo_table_ownership_or_absent(
    bq_client: Any,
    project_id: str,
    dataset_id: str,
    table_name: str,
) -> bool:
  """Verifies a BigQuery table is either demo-owned or confirmed absent.

  Returns:
      ``True`` if the table already exists and carries the demo ownership
      label, or ``False`` if ``get_table`` raised a confirmed 404 NotFound.

  Raises:
      RuntimeError: If the table exists without the demo ownership label (or
          with ``labels=None`` / non-mapping labels).
      Exception: Re-raises any non-404 ``get_table`` error (403, 503, network).
  """
  table_fqn = f"{project_id}.{dataset_id}.{table_name}"
  try:
    table_meta = bq_client.get_table(table_fqn)
  except Exception as exc:
    if _is_bq_not_found_error(exc):
      return False
    raise
  if table_meta is None:
    raise RuntimeError(
        f"Refusing to modify table `{table_fqn}`: missing demo "
        f"ownership label {DEMO_OWNERSHIP_LABEL_KEY}={DEMO_OWNERSHIP_LABEL_VALUE}."
    )
  labels = getattr(table_meta, "labels", None)
  if (
      not isinstance(labels, Mapping)
      or labels.get(DEMO_OWNERSHIP_LABEL_KEY) != DEMO_OWNERSHIP_LABEL_VALUE
  ):
    raise RuntimeError(
        f"Refusing to modify pre-existing table `{table_fqn}`: missing demo "
        f"ownership label {DEMO_OWNERSHIP_LABEL_KEY}={DEMO_OWNERSHIP_LABEL_VALUE}."
    )
  return True


def apply_demo_table_label(
    bq_client: Any,
    project_id: str,
    dataset_id: str,
    table_name: str,
) -> bool:
  """Tags a newly created BigQuery table with the demo ownership label."""
  table_fqn = f"{project_id}.{dataset_id}.{table_name}"
  try:
    table_meta = bq_client.get_table(table_fqn)
  except Exception as exc:
    if _is_bq_not_found_error(exc):
      return False
    raise
  if table_meta is None:
    return False
  labels = getattr(table_meta, "labels", None)
  updated = dict(labels) if isinstance(labels, Mapping) else {}
  if updated.get(DEMO_OWNERSHIP_LABEL_KEY) == DEMO_OWNERSHIP_LABEL_VALUE:
    return True
  updated[DEMO_OWNERSHIP_LABEL_KEY] = DEMO_OWNERSHIP_LABEL_VALUE
  table_meta.labels = updated
  bq_client.update_table(table_meta, ["labels"])
  return True
