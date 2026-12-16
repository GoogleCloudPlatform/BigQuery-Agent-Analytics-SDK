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

"""Deterministic S1/S2/S3 trajectory extractors with zero LLM calls."""

from __future__ import annotations

import base64
import bisect
from collections.abc import Callable, Mapping, Sequence
import contextvars
import functools
import html
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, NamedTuple
import unicodedata
import urllib.parse

if __package__:
  from .table_guard import has_disallowed_fallback_non_ascii_char
  from .table_guard import is_safe_fallback_supplementary_codepoint
else:  # Standalone file loaders have no package context.
  from analytics.table_guard import has_disallowed_fallback_non_ascii_char
  from analytics.table_guard import is_safe_fallback_supplementary_codepoint

DEFAULT_S3_MAX_CHARS = 4800

_NON_ASCII_UNICODE_HWS: frozenset[str] = frozenset(
    chr(cp)
    for cp in range(0x80, 0x10000)
    if unicodedata.category(chr(cp)) == "Zs"
)
_NON_ASCII_HWS_TO_SPACE_TABLE: dict[int, str] = {
    ord(c): " " for c in _NON_ASCII_UNICODE_HWS
}
_NON_ASCII_UNICODE_LINE_SEPS: frozenset[str] = frozenset("\u2028\u2029")
_NON_ASCII_UNICODE_SPACES: frozenset[str] = (
    _NON_ASCII_UNICODE_HWS | _NON_ASCII_UNICODE_LINE_SEPS
)
_UNICODE_CONN_WS_CLASS = "".join(
    re.escape(c) for c in sorted(_NON_ASCII_UNICODE_SPACES)
)
_EMBED_TOKEN_LIMIT = 2048

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_KEY_SEP_RE = re.compile(r"[^A-Za-z0-9_]+")
_KEY_SEGMENT_SEP_RE = re.compile(r"[./:\s]+")
_SAFE_DIAGNOSTIC_SCALAR_KEYS = frozenset(
    {
        "auth_error",
        "auth_status",
        "auth_reason",
        "auth_mode",
        "auth_method",
        "auth_scheme",
        "auth_provider",
        "auth_type",
        "credential_type",
        "credential_status",
        "credential_error",
        "credential_provider",
        "author",
        "authority",
        "oauth_state",
        "error_code",
        "status_code",
        "tail_code",
    }
)
_SAFE_SMALL_COUNT_KEYS = frozenset(
    {
        "cookies",
        "cookie_count",
        "credential_count",
        "credentials_count",
        "auth_count",
        "auth_retry_count",
        "auth_failure_count",
    }
)
_MAX_SAFE_COUNT_VALUE = 999
_LLM_METRIC_COUNT_KEYS = frozenset({"token_count"})
_MAX_LLM_METRIC_COUNT_VALUE = 10_000_000
_ALL_SAFE_COUNT_KEYS = _SAFE_SMALL_COUNT_KEYS | _LLM_METRIC_COUNT_KEYS
_SAFE_AUTH_STATUS_VALUES = frozenset(
    {
        "failed",
        "failure",
        "error",
        "denied",
        "rejected",
        "revoked",
        "expired",
        "invalid",
        "missing",
        "required",
        "timeout",
        "timed_out",
        "unauthorized",
        "unauthenticated",
        "forbidden",
        "ok",
        "success",
        "succeeded",
        "passed",
        "valid",
        "verified",
        "enabled",
        "disabled",
        "skipped",
        "none",
        "null",
        "true",
        "false",
        "pending",
        "unknown",
    }
)
_PROSE_PREDICATE_WORDS = _SAFE_AUTH_STATUS_VALUES | frozenset(
    {
        "bad",
        "wrong",
        "incorrect",
        "empty",
        "blank",
        "weak",
        "not",
        "too",
        "a",
        "an",
        "the",
    }
)
_SAFE_SCALAR_KEY_SUFFIXES: tuple[str, ...] = (
    "_file",
    "_path",
    "_filename",
    "_filepath",
)
_SAFE_CONTAINER_METADATA_KEYS = frozenset(
    {
        "client_id",
        "http_method",
        "httpmethod",
        "http_status",
        "httpstatus",
        "region",
        "zone",
        "trace_id",
        "span_id",
        "request_id",
        "correlation_id",
        "project_id",
        "environment",
        "env",
        "service_name",
        "api_version",
        "sdk_version",
    }
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:pass_?words?(?:$|[_\d])|passwd(?:$|[_\d])|pwd(?:$|[_\d])|"
    r"passphrase(?:$|[_\d])|client_?secrets?(?:$|[_\d])|"
    r"secret_?keys?(?:$|[_\d])|secret_?access_?keys?(?:$|[_\d])|"
    r"aws_?secret_?access_?keys?(?:$|[_\d])|secrets?(?:$|[_\d])|"
    r"private_?keys?(?:$|[_\d])|api_?keys?(?:$|[_\d])|apikeys?(?:$|[_\d])|"
    r"signing_?keys?(?:$|[_\d])|encryption_?keys?(?:$|[_\d])|"
    r"master_?keys?(?:$|[_\d])|connection_?string(?:$|[_\d])|"
    r"database_?url(?:$|[_\d])|(?:^|_)dsn(?:$|[_\d])|"
    r"(?:set_?)?cookies?(?:$|[_\d])|(?:^|_)jwt(?:$|[_\d])|"
    r"(?:^|_)oauth(?:$|[_\d])|"
    r"(?:auth|access|refresh|id|bearer|session|oauth|csrf|secret|api|github|"
    r"request)_?tokens?(?:$|[_\d])|^token(?:_\d+|\d+)?$|"
    r"^token_count$|"
    r"authorization(?:$|[_\d])|"
    r"auth_?headers?(?:$|[_\d])|auth_?keys?(?:$|[_\d])|"
    r"auth_?secrets?(?:$|[_\d])|auth_?codes?(?:$|[_\d])|"
    r"auth_?response_?uri(?:$|[_\d])|auth_?credentials?(?:$|[_\d])|"
    r"(?:^|_)authentications?(?:$|[_\d])|(?:^|_)auth(?:$|[_\d])|"
    r"credentials?(?:$|[_\d]))",
    re.IGNORECASE,
)

# Step 1: Secret redaction runs first (key-aware + string patterns) so split
# tokens never leak into _ai_index_trajectory or downstream HTML reports.
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")

# Bound unkeyed bare-JWT regex scans to standard JOSE header/payload sizes
# (512-char header, 65,536-char JWS/JWE payload) to prevent DoS on arbitrary
# dotted Base64-like prose; once JOSE header & payload validate, JWS signatures
# (including glued suffixes like ``<jwt>-1`` and >1,024-char RSA-8192 sigs)
# are unbounded.
_BARE_JWT_MAX_HDR_LEN = 512
_BARE_JWT_MAX_PAYLOAD_LEN = 65536
_B64URL_NOPAD_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_BARE_JWT_BODY_PATTERN = (
    rf"(?P<hdr>eyJ[A-Za-z0-9_-]{{2,{_BARE_JWT_MAX_HDR_LEN}}}={{0,2}})\."
    rf"(?P<seg2>[A-Za-z0-9_-]{{0,{_BARE_JWT_MAX_PAYLOAD_LEN}}}={{0,2}})\."
    r"(?P<seg3>(?:[A-Za-z0-9_-]+={0,2})?)"
    r"(?:"
    r"(?=\.[A-Za-z0-9_-])"
    r"(?:"
    rf"\.(?P<seg4>[A-Za-z0-9_-]{{1,{_BARE_JWT_MAX_PAYLOAD_LEN}}})"
    r"\.(?P<seg5>[A-Za-z0-9_-]{1,256})(?![A-Za-z0-9_=-])"
    r")?"
    r"|"
    r"(?![A-Za-z0-9_=-])"
    r")"
)
_BARE_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])" + _BARE_JWT_BODY_PATTERN)
_ESCAPED_JSON_BARE_JWT_RE = re.compile(
    r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_-]))" + _BARE_JWT_BODY_PATTERN
)


def _is_valid_b64url_len(seg: str, *, allow_pad: bool) -> bool:
  if not allow_pad and "=" in seg:
    return False
  core = seg.rstrip("=")
  return len(core) % 4 != 1


def _decode_jose_header_dict(hdr_b64: str) -> dict[str, Any] | None:
  """Decodes a candidate JOSE Base64url header into a non-empty JSON dict."""
  core = hdr_b64.rstrip("=")
  if len(core) % 4 == 1:
    return None
  padded = core + ("=" * (-len(core) % 4))
  try:
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    obj = json.loads(raw.decode("utf-8"))
  except (ValueError, UnicodeDecodeError):
    return None
  return obj if isinstance(obj, dict) and obj else None


def _resolve_bare_jwt_match_end(m: re.Match[str]) -> int | None:
  """Returns end offset to redact as JWE or JWS, else None."""
  hdr_obj = _decode_jose_header_dict(m.group("hdr"))
  if hdr_obj is None:
    return None
  alg = hdr_obj.get("alg")
  if not isinstance(alg, str) or not (1 <= len(alg) <= 64):
    return None
  seg2 = m.group("seg2")
  seg3 = m.group("seg3")
  seg4 = m.group("seg4")
  seg5 = m.group("seg5")
  # Try 5-part JWE first when all 5 segments are present; fall back to 3-part JWS
  # if JWE criteria fail (e.g. ``<JWS>.json.gz`` or ``<JWS>.1.2``).
  if seg4 is not None and seg5 is not None:
    enc = hdr_obj.get("enc")
    if (
        isinstance(enc, str)
        and 1 <= len(enc) <= 64
        and len(seg2) <= 512
        and 1 <= len(seg3) <= 256
        and _is_valid_b64url_len(seg2, allow_pad=False)
        and _is_valid_b64url_len(seg3, allow_pad=False)
        and _is_valid_b64url_len(seg4, allow_pad=False)
        and _is_valid_b64url_len(seg5, allow_pad=False)
    ):
      return m.end()
  # Validate 3-part JWS (hdr.seg2.seg3).
  if len(seg2) < 2 or not _is_valid_b64url_len(seg2, allow_pad=True):
    return None
  end3 = m.end("seg3")
  src = m.string
  if seg3:
    return end3
  # Unsecured JWS (``alg == "none"``, empty signature) cannot be followed by
  # ``.<b64url>``.
  if (
      end3 + 1 < len(src)
      and src[end3] == "."
      and src[end3 + 1] in _B64URL_NOPAD_CHARS
  ):
    return None
  return end3 if alg.lower() == "none" else None


def _scrub_bare_jwts_in_text(
    text: str, pattern: re.Pattern[str], *, check_escaped_bs: bool = False
) -> str:
  """Scrubs bare JWTs in O(N), falling back to next segment after failed hdr."""
  if "eyJ" not in text or "." not in text:
    return text
  out: list[str] = []
  emit_idx = 0
  pos = 0
  n = len(text)
  while pos < n:
    m = pattern.search(text, pos)
    if m is None:
      break
    m_start = m.start()
    skip_even_bs = False
    if (
        check_escaped_bs
        and m_start >= 2
        and text[m_start - 2 : m_start] in ("\\n", "\\t", "\\r")
    ):
      p = m_start - 2
      bs = 0
      while p >= 0 and text[p] == "\\":
        bs += 1
        p -= 1
      if bs % 2 == 0:
        skip_even_bs = True
    if not skip_even_bs:
      end_pos = _resolve_bare_jwt_match_end(m)
      if end_pos is not None:
        out.append(text[emit_idx:m_start])
        out.append("[REDACTED]")
        emit_idx = end_pos
        pos = end_pos
        continue
    dot_pos = text.find(".", m_start, m.end())
    pos = (dot_pos + 1) if dot_pos != -1 else (m_start + 3)
  if emit_idx == 0:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


def _scrub_complete_pem_blocks(text: str) -> str:
  """Redacts complete BEGIN..END private key PEM blocks in strict O(N) time."""
  if "-----BEGIN" not in text or "-----END" not in text:
    return text
  scan_text = _pem_header_scan_view(text)
  out: list[str] = []
  emit_idx = 0
  search_pos = 0
  while True:
    m_begin = _PEM_BEGIN_RE.search(scan_text, search_pos)
    if m_begin is None:
      break
    m_end = _PEM_END_RE.search(scan_text, m_begin.end())
    if m_end is None:
      break
    out.append(text[emit_idx : m_begin.start()])
    out.append("[REDACTED]")
    emit_idx = m_end.end()
    search_pos = emit_idx
  if emit_idx == 0:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


_SCHEME_HWS_RE = rf"[ \t{_UNICODE_CONN_WS_CLASS}]"
_ESCAPED_SCHEME_WS_RE = rf"(?:{_SCHEME_HWS_RE}|[\r\n]|\\[trn])"
_SCHEME_RAW_FOLLOWING_CONNECTOR_VALUE_RE = re.compile(
    rf"{_SCHEME_HWS_RE}*(?::|=|is\b){_SCHEME_HWS_RE}*(?=\S)",
    re.IGNORECASE,
)
_SCHEME_ESCAPED_FOLLOWING_CONNECTOR_VALUE_RE = re.compile(
    rf"{_SCHEME_HWS_RE}*(?::|=|(?:is|are)\b){_SCHEME_HWS_RE}*"
    r"(?!(?:\s|\\[trn]))(?=.)",
    re.IGNORECASE,
)
_SCHEME_FOLLOWING_VALUE_RE = re.compile(rf"{_SCHEME_HWS_RE}*(?=\S)")
_SCHEME_ESCAPED_FOLLOWING_VALUE_RE = re.compile(
    rf"{_SCHEME_HWS_RE}*(?!(?:\s|\\[trn]))(?=.)"
)
_SCHEME_RAILS_QUOTE_RE = re.compile(r'(?:"|\\")')
_SCHEME_LINE_BREAK_RE = re.compile(r"[\r\n\u2028\u2029]|\\[rn]")
_SCHEME_SAFE_FOLLOWING_ASSIGNMENT_RE = re.compile(
    r"(?P<key>(?i:status|reason|error|error_code|status_code|tail_code))"
    rf"{_SCHEME_HWS_RE}*={_SCHEME_HWS_RE}*"
    r"(?P<value>[A-Za-z_]{1,32})"
    r"(?=$|[\s,;)}\]\"']|\\[trn])",
)
_SCHEME_SAFE_FOLLOWING_RECORD_RE = re.compile(
    r"(?i:(?:status|reason|error|error_code|status_code|tail_code))"
    rf"{_SCHEME_HWS_RE}*(?::|=){_SCHEME_HWS_RE}*\S"
)
_SAFE_SCHEME_DIAGNOSTIC_CODES = frozenset(
    {
        "ACCESS_DENIED",
        "AUTH_FAILED",
        "CARD_EXPIRED",
        "CREDENTIALS_INVALID",
        "NOT_FOUND",
        "REQUEST_TIMEOUT",
        "TOKEN_EXPIRED",
    }
)
_SCHEME_TOKEN_DELIMITERS_RE = r"\s\"\',;)}\]\\"
_RAW_SCHEME_TOKEN_RE = rf"[^{_SCHEME_TOKEN_DELIMITERS_RE}]+"
_ESCAPED_SCHEME_TOKEN_RE = rf"(?:\\/|[^{_SCHEME_TOKEN_DELIMITERS_RE}])+"
_BARE_SCHEME_TOKEN_RE = r"[A-Za-z0-9._~+/=-]{6,}"
_ESCAPED_BARE_SCHEME_TOKEN_RE = r"(?:[A-Za-z0-9._~+/=-]|\\/){6,}"


def _is_anchored_sensitive_scheme_label(candidate: str) -> bool:
  """Returns whether a whole candidate is a known sensitive label."""
  norm = _normalize_key_name(candidate)
  return norm in _CANONICAL_SENSITIVE_KEY_EXACT or norm.endswith(
      _CANONICAL_SENSITIVE_KEY_SUFFIXES
  )


def _is_exact_sensitive_scheme_label(candidate: str) -> bool:
  """Returns whether a whole candidate is an exact sensitive label."""
  return _normalize_key_name(candidate) in _CANONICAL_SENSITIVE_KEY_EXACT


def _scheme_multiword_label_at(text: str, start: int) -> tuple[str, int] | None:
  """Returns a bounded exact multiword sensitive label and connector end."""
  limit = min(len(text), start + 129)
  pos = start
  while pos < limit:
    connector = _QUOTED_CONN_RE.match(text, pos, limit)
    if connector is not None:
      label = text[start:pos].rstrip(" \t")
      if " " in label or "\t" in label:
        norm = _normalize_key_name(label)
        if norm in _CANONICAL_SENSITIVE_KEY_EXACT:
          return label, connector.end()
      return None
    if text[pos] in "\r\n" or text.startswith(("\\r", "\\n"), pos):
      return None
    pos += 1
  return None


def _scheme_candidate_is_sensitive_label(
    match: re.Match[str], *, escaped: bool = False
) -> bool:
  """Returns whether a scheme credential match is really a KV label."""
  candidate = match.group(0)[len(match.group(1)) :]
  if _SCHEME_LINE_BREAK_RE.search(match.group(1)) is not None:
    candidate_start = match.start() + len(match.group(1))
    multiword_label = _scheme_multiword_label_at(match.string, candidate_start)
    if multiword_label is not None:
      _, connector_end = multiword_label
      val_start, _ = _skip_kv_whitespace(match.string, connector_end)
      if val_start < len(match.string):
        return True
    kv_match = _BARE_KV_RE.match(
        match.string,
        candidate_start,
        min(len(match.string), candidate_start + 129),
    )
    if kv_match is not None:
      matched_key, _, val_start, _, _ = _resolve_bare_or_path_kv(
          match.string, kv_match
      )
      if (
          matched_key is not None
          and _is_anchored_sensitive_scheme_label(matched_key)
          and val_start < len(match.string)
          and match.string[val_start] not in ":="
      ):
        return True
    safe_assignment = _SCHEME_SAFE_FOLLOWING_ASSIGNMENT_RE.match(
        match.string, candidate_start
    )
    if safe_assignment is not None and (
        safe_assignment["value"] in _SAFE_SCHEME_DIAGNOSTIC_CODES
        or safe_assignment["value"].lower() in _SAFE_AUTH_STATUS_VALUES
    ):
      return True
    has_connector = candidate.endswith((":", "="))
    label = candidate[:-1] if has_connector else candidate
    if not label or not _is_anchored_sensitive_scheme_label(label):
      return False
    following_re = (
        (
            _SCHEME_ESCAPED_FOLLOWING_VALUE_RE
            if escaped
            else _SCHEME_FOLLOWING_VALUE_RE
        )
        if has_connector
        else (
            _SCHEME_ESCAPED_FOLLOWING_CONNECTOR_VALUE_RE
            if escaped
            else _SCHEME_RAW_FOLLOWING_CONNECTOR_VALUE_RE
        )
    )
    return following_re.match(match.string, match.end()) is not None

  # A complete sensitive label plus connector remains available to the KV
  # scrubber. Base64 padding and internal message colons are not label proof.
  if candidate.endswith((":", "=")):
    label = candidate[:-1]
    if _is_exact_sensitive_scheme_label(label):
      following_re = (
          _SCHEME_ESCAPED_FOLLOWING_VALUE_RE
          if escaped
          else _SCHEME_FOLLOWING_VALUE_RE
      )
      if following_re.match(match.string, match.end()) is not None:
        return True
  if candidate.lower() != "token=":
    return False
  return _SCHEME_RAILS_QUOTE_RE.match(match.string, match.end()) is not None


def _redact_authorization_scheme_match(match: re.Match[str]) -> str:
  if _scheme_candidate_is_sensitive_label(match):
    return match.group(0)
  return match.group(1) + "[REDACTED]"


def _redact_bare_scheme_match(match: re.Match[str]) -> str:
  if _scheme_candidate_is_sensitive_label(match):
    return match.group(0)
  candidate = match.group(0)[len(match.group(1)) :]
  if candidate.lower() == "tokens":
    return match.group(0)
  return match.group(1) + "[REDACTED]"


def _redact_escaped_authorization_scheme_match(match: re.Match[str]) -> str:
  if _scheme_candidate_is_sensitive_label(match, escaped=True):
    return match.group(0)
  return match.group(1) + "[REDACTED]"


def _redact_escaped_bare_scheme_match(match: re.Match[str]) -> str:
  if _scheme_candidate_is_sensitive_label(match, escaped=True):
    return match.group(0)
  return match.group(1) + "[REDACTED]"


_SECRET_RULES: tuple[
    tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...
] = (
    (
        re.compile(
            r"(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)"
            rf"(?:\[REDACTED\]{_ESCAPED_SCHEME_TOKEN_RE}|"
            rf"(?!\[REDACTED\](?=$|[{_SCHEME_TOKEN_DELIMITERS_RE}]))"
            rf"{_ESCAPED_SCHEME_TOKEN_RE})",
            re.IGNORECASE,
        ),
        _redact_authorization_scheme_match,
    ),
    (
        re.compile(
            r"\b((?:Bearer|Basic)\s+)"
            r"(?!\[REDACTED\])"
            rf"{_ESCAPED_BARE_SCHEME_TOKEN_RE}"
            r"(?![A-Za-z0-9._~+/=-]|\/)",
            re.IGNORECASE,
        ),
        _redact_bare_scheme_match,
    ),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
    (
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
            r"sk-[A-Za-z0-9_-]{16,})\b"
        ),
        "[REDACTED]",
    ),
)

_ESCAPED_JSON_SECRET_RULES: tuple[
    tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...
] = (
    (
        re.compile(
            r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_]))"
            rf"(Authorization{_ESCAPED_SCHEME_WS_RE}*:"
            rf"{_ESCAPED_SCHEME_WS_RE}*(?:Bearer|Basic|Token)"
            rf"{_ESCAPED_SCHEME_WS_RE}+)"
            rf"(?:\[REDACTED\]{_ESCAPED_SCHEME_TOKEN_RE}|"
            rf"(?!\[REDACTED\](?=$|[{_SCHEME_TOKEN_DELIMITERS_RE}]))"
            rf"{_ESCAPED_SCHEME_TOKEN_RE})",
            re.IGNORECASE,
        ),
        _redact_escaped_authorization_scheme_match,
    ),
    (
        re.compile(
            r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_]))"
            rf"((?:Bearer|Basic){_ESCAPED_SCHEME_WS_RE}+)"
            r"(?!\[REDACTED\])"
            rf"{_ESCAPED_BARE_SCHEME_TOKEN_RE}"
            r"(?![A-Za-z0-9._~+/=-]|\\/)",
            re.IGNORECASE,
        ),
        _redact_escaped_bare_scheme_match,
    ),
    (
        re.compile(
            r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_]))"
            r"ya29\.[A-Za-z0-9._-]+(?![A-Za-z0-9._-])"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_]))"
            r"AIza[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"(?:^|(?<=\\[trn])|(?<![A-Za-z0-9_]))"
            r"(?:gh[pousr]_[A-Za-z0-9_]{16,}(?![A-Za-z0-9_])|"
            r"github_pat_[A-Za-z0-9_]{16,}(?![A-Za-z0-9_])|"
            r"sk-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-]))"
        ),
        "[REDACTED]",
    ),
)


def _apply_escaped_json_secret_rules(
    text: str, *, protected_char: str = ""
) -> str | None:
  """Applies _SECRET_RULES and escaped-JSON-boundary secret patterns.

  With protected_char, returns None when a secret match covers that
  character, so the caller can fail closed instead of letting a scan mask
  join a credential and hide the label after it.
  """
  out = _scrub_complete_pem_blocks(text)
  for pat, repl in _SECRET_RULES:
    if protected_char:
      if any(protected_char in m.group(0) for m in pat.finditer(out)):
        return None

      def _protected_sub_match(
          m: re.Match[str],
          _repl: str | Callable[[re.Match[str]], str] = repl,
      ) -> str:
        if protected_char in m.group(0):
          return m.group(0)
        if callable(_repl):
          return _repl(m)
        return m.expand(_repl)

      out = pat.sub(_protected_sub_match, out)
    else:
      out = pat.sub(repl, out)
  out = _scrub_bare_jwts_in_text(out, _BARE_JWT_RE, check_escaped_bs=False)
  if "\\" not in out:
    return out
  for pat, repl in _ESCAPED_JSON_SECRET_RULES:
    if protected_char:
      if any(protected_char in m.group(0) for m in pat.finditer(out)):
        return None

    def _sub_match(
        m: re.Match[str],
        _repl: str | Callable[[re.Match[str]], str] = repl,
    ) -> str:
      pos = m.start()
      src = m.string
      if protected_char and protected_char in m.group(0):
        return m.group(0)
      if pos >= 2 and src[pos - 2 : pos] in ("\\n", "\\t", "\\r"):
        p = pos - 2
        bs = 0
        while p >= 0 and src[p] == "\\":
          bs += 1
          p -= 1
        if bs % 2 == 0:
          return m.group(0)
      if callable(_repl):
        return _repl(m)
      return m.expand(_repl)

    out = pat.sub(_sub_match, out)
  return _scrub_bare_jwts_in_text(
      out, _ESCAPED_JSON_BARE_JWT_RE, check_escaped_bs=True
  )


_QUOTED_STRUCTURAL_CONN_RE = re.compile(
    rf"(?:[ \t\r\n{_UNICODE_CONN_WS_CLASS}]|\\[trn])*[:=]"
)
_QUOTED_CONN_RE = re.compile(
    rf"(?:[ \t\r\n{_UNICODE_CONN_WS_CLASS}]|\\[trn])*[:=]|"
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])+(?:is|are)"
    rf"(?:(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])*:|(?=\s|\\[trn]))",
    re.IGNORECASE,
)
_JSON_SCALAR_START_RE = re.compile(
    r"(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)"
    r"(?=$|[\s,;)}\]\"']|\\[trn])"
)
_JSON_BOOL_OR_NULL_RE = re.compile(
    r"(?:true|false|null)(?=$|[\s,;)}\]\"']|\\[trn])"
)
_JSON_NUMBER_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")
_NON_ASCII_IS_ARE_CONN_RE = re.compile(
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])(?:is|are)(?=\s|\\[trn])",
    re.IGNORECASE,
)
_BARE_KV_RE = re.compile(
    r"(?:(?<=\\[trn])|(?<![A-Za-z0-9_./-]))[./-]*(?P<bare>[A-Za-z0-9_]"
    r"[A-Za-z0-9_./-]*)"
    rf"(?P<conn>(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*[:=]|"
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])+(?:is|are)"
    rf"(?:(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*:|(?=\s|\\[trn])))",
    re.IGNORECASE,
)
_UNANCHORED_BARE_KV_RE = re.compile(
    r"[./-]*(?P<bare>[A-Za-z0-9_][A-Za-z0-9_./-]*)"
    rf"(?P<conn>(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*[:=]|"
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])+(?:is|are)"
    rf"(?:(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*:|(?=\s|\\[trn])))",
    re.IGNORECASE,
)
_KV_SCAN_NEXT_RE = re.compile(
    r"""\\["'trn]|["']|"""
    r"(?:(?<=\\[trn])|(?<![A-Za-z0-9_./-]))[./-]*(?P<bare>[A-Za-z0-9_]"
    r"[A-Za-z0-9_./-]*)"
    rf"(?P<conn>(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*[:=]|"
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[trn])+(?:is|are)"
    rf"(?:(?:[ \t{_UNICODE_CONN_WS_CLASS}]|\\[tr])*:|(?=\s|\\[trn])))",
    re.IGNORECASE,
)
_WORD_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
_PATH_SEG_START_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)
_WORD_START_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_"
)
_MULTIWORD_KEY_TAIL_WORDS = frozenset(
    {
        "key",
        "keys",
        "string",
        "url",
        "header",
        "headers",
        "code",
        "codes",
        "uri",
        "data",
        "info",
        "value",
        "payload",
        "result",
    }
)
_SAFE_TOKEN_PREFIX_WORDS = frozenset(
    {
        "prompt",
        "input",
        "output",
        "completion",
        "total",
        "max",
        "cached",
        "thinking",
        "billable",
    }
)
_HTTP_REQUEST_METHODS = frozenset(
    {
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "HEAD",
        "OPTIONS",
        "TRACE",
        "CONNECT",
    }
)
_HTTP_STATUS_CODE_RE = re.compile(r"[1-5]\d{2}")
_PY_STR_PREFIX_RE = re.compile(r"""[rRuUbBfF]{1,2}(?=["'])""")
_CTOR_PREFIX_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*(?=\()")
_QUERY_PARAM_AFTER_AMP_RE = re.compile(r"&(?P<param>[A-Za-z_][A-Za-z0-9_.-]*)=")
_URL_DELIM_KV_RE = re.compile(r"[&,;][A-Za-z_][A-Za-z0-9_.-]*=")
_URL_STOP_CHARS = frozenset("/?#&|<>*\"',;}])")
_URL_AUTH_HARD_STOP_CHARS = frozenset('/?#"<>|{}[]')
_COMMON_URL_HOST_TLDS = frozenset(
    {
        "com",
        "org",
        "net",
        "edu",
        "gov",
        "io",
        "co",
        "dev",
        "app",
        "ai",
        "cloud",
        "local",
        "internal",
        "corp",
        "lan",
        "home",
        "test",
        "example",
        "invalid",
    }
)
_URL_EMAIL_PARAM_KEYS = frozenset(
    {
        "email",
        "mail",
        "user_email",
        "contact",
        "recipient",
        "sender",
        "to",
        "from",
        "cc",
        "bcc",
        "reply_to",
    }
)
_URL_EMAIL_OR_REDIRECT_PARAM_KEYS = _URL_EMAIL_PARAM_KEYS | frozenset(
    {
        "next",
        "redirect",
        "callback",
        "return_to",
        "continue",
    }
)
_COLON_CHAIN_CONTAINER_KEYS = frozenset(
    {
        "auth",
        "authentication",
        "authentications",
        "oauth",
        "oauth2",
        "credentials",
        "credential",
        "secrets",
        "secret",
        "authorization",
    }
)
_COMPOUND_CONTAINER_SUFFIXES: tuple[str, ...] = (
    "_auth",
    "_authentication",
    "_oauth",
    "_oauth2",
    "_credentials",
    "_credential",
    "_creds",
    "_secrets",
    "_config",
    "_store",
    "_settings",
    "_params",
    "_env",
    "_context",
    "_ctx",
    "_section",
    "_vault",
    "_manager",
)
_PURE_COLON_CONTAINER_KEYS = frozenset(
    {
        "auth",
        "authentication",
        "authentications",
        "oauth",
        "oauth2",
        "credentials",
        "credential",
        "creds",
        "secrets",
    }
)


def _has_compound_container_suffix(key_norm: str) -> bool:
  """Returns True when ``key_norm`` ends with a compound container suffix."""
  return key_norm.endswith(_COMPOUND_CONTAINER_SUFFIXES)


def _is_compound_container_parent(key_bare: str) -> bool:
  """Returns True when ``key_bare`` names a compound container parent."""
  tail = key_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
  tail_norm = _normalize_key_name(tail)
  return tail_norm in _COLON_CHAIN_CONTAINER_KEYS or (
      _has_compound_container_suffix(tail_norm)
      and is_sensitive_key(tail, is_container=True)
  )


def _is_scalar_cred_parent(key_bare: str) -> bool:
  """Returns True when ``key_bare`` names a scalar credential parent."""
  tail = key_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
  norm = _normalize_key_name(tail)
  return (
      is_sensitive_key(tail, is_container=False)
      and norm not in _PURE_COLON_CONTAINER_KEYS
      and not _has_compound_container_suffix(norm)
  )


_CANONICAL_SENSITIVE_KEY_EXACT = frozenset(
    {
        "password",
        "passwords",
        "passwd",
        "pwd",
        "passphrase",
        "secret",
        "secrets",
        "client_secret",
        "client_secrets",
        "secret_key",
        "secret_keys",
        "secret_access_key",
        "secret_access_keys",
        "aws_secret_access_key",
        "aws_secret_access_keys",
        "private_key",
        "private_keys",
        "api_key",
        "api_keys",
        "apikey",
        "apikeys",
        "signing_key",
        "signing_keys",
        "encryption_key",
        "encryption_keys",
        "master_key",
        "master_keys",
        "connection_string",
        "database_url",
        "dsn",
        "cookie",
        "cookies",
        "set_cookie",
        "set_cookies",
        "jwt",
        "oauth",
        "token",
        "tokens",
        "auth_token",
        "auth_tokens",
        "access_token",
        "access_tokens",
        "refresh_token",
        "refresh_tokens",
        "id_token",
        "id_tokens",
        "bearer_token",
        "bearer_tokens",
        "session_token",
        "session_tokens",
        "oauth_token",
        "oauth_tokens",
        "csrf_token",
        "csrf_tokens",
        "secret_token",
        "secret_tokens",
        "api_token",
        "api_tokens",
        "github_token",
        "github_tokens",
        "request_token",
        "request_tokens",
        "authorization",
        "auth_header",
        "auth_headers",
        "auth_key",
        "auth_keys",
        "auth_secret",
        "auth_secrets",
        "auth_code",
        "auth_codes",
        "auth_response_uri",
        "auth_credentials",
        "authentication",
        "authentications",
        "auth",
        "credential",
        "credentials",
    }
)
_COMPOUND_SENSITIVE_KEY_TAILS = frozenset(
    {
        "key",
        "keys",
        "access_key",
        "access_keys",
        "code",
        "codes",
        "header",
        "headers",
        "response_uri",
        "credentials",
        "credential",
        "string",
        "url",
        "secret",
        "secrets",
        "token",
        "tokens",
        "password",
        "passwords",
    }
)
_CANONICAL_SENSITIVE_KEY_SUFFIXES: tuple[str, ...] = (
    "_password",
    "_passwords",
    "_passwd",
    "_pwd",
    "_passphrase",
    "_passphrases",
    "_secret",
    "_secrets",
    "_token",
    "_tokens",
    "_api_key",
    "_api_keys",
    "_apikey",
    "_apikeys",
    "_private_key",
    "_private_keys",
    "_access_key",
    "_access_keys",
    "_secret_key",
    "_secret_keys",
    "_signing_key",
    "_signing_keys",
    "_encryption_key",
    "_encryption_keys",
    "_master_key",
    "_master_keys",
    "_database_url",
    "_connection_string",
    "_cookie",
    "_cookies",
    "_dsn",
    "_jwt",
    "_authorization",
    "_auth_header",
    "_auth_headers",
    "_auth_code",
    "_auth_codes",
    "_auth_key",
    "_auth_keys",
    "_auth_secret",
    "_auth_secrets",
    "_auth_response_uri",
    "_auth_credentials",
    "_credentials",
    "_credential",
)
_BARE_VAL_STOP_CHARS = frozenset("\"',;)}]")
_BARE_END_SCAN_RE = re.compile(r"[^\s,;)}\]\"'\\&]+")
_COOKIE_NAME_SCAN_RE = re.compile(r"[^\s\\;)}\]{\[\(=,\"':]+")
_SET_COOKIE_BOOL_ATTRS = frozenset(
    {"httponly", "secure", "partitioned", "discard", "sameparty"}
)
_COOKIE_KV_CONN_RE = re.compile(
    rf"[ \t{_UNICODE_CONN_WS_CLASS}]*[:=]|"
    rf"[ \t{_UNICODE_CONN_WS_CLASS}]+(?:is|are)"
    rf"(?:[ \t{_UNICODE_CONN_WS_CLASS}]*:|(?=\s|\\[trn]))",
    re.IGNORECASE,
)
_COOKIE_NESTED_HDR_RE = re.compile(
    rf"(?i)(?:set-)?cookie[ \t{_UNICODE_CONN_WS_CLASS}]*:"
)


def _is_nested_cookie_hdr_at(text: str, idx: int) -> bool:
  """Returns True if ``idx`` starts word-bounded ``Cookie:``/``Set-Cookie:``."""
  if idx < 0 or idx >= len(text) or text[idx] not in ("c", "C", "s", "S"):
    return False
  if idx > 0 and (text[idx - 1].isalnum() or text[idx - 1] in ("_", "-")):
    return False
  return _COOKIE_NESTED_HDR_RE.match(text, idx) is not None


_HTTP_COOKIE_DATE_RE = re.compile(
    r"[A-Za-z]{3},[ \t]+\d{1,2}[ \t-]+[A-Za-z]{3}[ \t-]+\d{2,4}"
    r"[ \t]+\d{2}:\d{2}:\d{2}[ \t]+GMT"
)
_NON_CONTAINER_VERSION_SEG_RE = re.compile(r"(?i)^v\d+$")
_AUTH_STATUS_CONTAINER_TOKS = (
    "auth",
    "oauth",
    "credential",
)
_SENSITIVE_CONTAINER_CTX_TOKS = (
    "auth",
    "secret",
    "credential",
    "token",
    "key",
)
_SENSITIVE_CHAIN_CTX_TOKS = (
    *_SENSITIVE_CONTAINER_CTX_TOKS,
    "pass",
    "pwd",
    "jwt",
    "dsn",
)


def _normalize_key_name_impl(key_name: str) -> str:
  raw = _KEY_SEP_RE.sub("_", key_name.strip()).strip("_")
  return _CAMEL_BOUNDARY_RE.sub(r"\1_\2", raw).lower()


@functools.lru_cache(maxsize=2048)
def _normalize_key_name_cached(key_name: str) -> str:
  return _normalize_key_name_impl(key_name)


def _normalize_key_name(key_name: str) -> str:
  if isinstance(key_name, str):
    if len(key_name) <= 128:
      return _normalize_key_name_cached(key_name)
    return _normalize_key_name_impl(key_name)
  key_str = str(key_name)
  if len(key_str) <= 128:
    return _normalize_key_name_cached(key_str)
  return _normalize_key_name_impl(key_str)


def _is_valid_colon_path_segment(seg: str) -> bool:
  """Returns True when ``seg`` is a sensitive container or known namespace."""
  if not seg:
    return False
  if "/" in seg or "." in seg:
    if _classify_colon_namespace_seg(seg, _normalize_key_name(seg))[0]:
      return True
    parts = [p.strip() for p in seg.split("/" if "/" in seg else ".")]
    return bool(parts) and all(_is_valid_colon_path_segment(p) for p in parts)
  if is_sensitive_key(seg, is_container=True) or _extract_container_colon_head(
      seg
  ):
    return True
  return _classify_colon_namespace_seg(seg, _normalize_key_name(seg))[0]


@functools.lru_cache(maxsize=2048)
def _has_unknown_path_segment_cached(path: str) -> bool:
  """Cached check for unknown segments in ``/`` or ``.``-delimited paths."""
  return any(
      not _is_valid_colon_path_segment(part)
      for raw_part in _KEY_SEGMENT_SEP_RE.split(path.strip())
      if (part := raw_part.strip())
  )


def _has_unknown_path_segment(path: str) -> bool:
  """Returns True when a ``/`` or ``.``-delimited path has an unknown seg."""
  if "/" not in path and "." not in path:
    return False
  if len(path) <= 128:
    return _has_unknown_path_segment_cached(path)
  return any(
      not _is_valid_colon_path_segment(part)
      for raw_part in _KEY_SEGMENT_SEP_RE.split(path.strip())
      if (part := raw_part.strip())
  )


@functools.lru_cache(maxsize=2048)
def _extract_valid_scalar_path_leaf_norm_cached(key_name: str) -> str:
  """Cached implementation of _extract_valid_scalar_path_leaf_norm."""
  colon_segs = [
      s for raw_s in key_name.strip().split(":") if (s := raw_s.strip())
  ]
  if not colon_segs:
    return ""
  if any(not _is_valid_colon_path_segment(seg) for seg in colon_segs[:-1]):
    return ""
  leaf_seg = colon_segs[-1]
  if "/" in leaf_seg or "." in leaf_seg or any(ch.isspace() for ch in leaf_seg):
    parts = [
        p
        for raw_p in _KEY_SEGMENT_SEP_RE.split(leaf_seg)
        if (p := raw_p.strip())
    ]
    if not parts:
      return ""
    if any(not _is_valid_colon_path_segment(part) for part in parts[:-1]):
      return ""
    return _normalize_key_name(parts[-1])
  return _normalize_key_name(leaf_seg)


def _extract_valid_scalar_path_leaf_norm(key_name: str) -> str:
  """Returns normalized leaf key if all path prefixes are safe or known."""
  if isinstance(key_name, str) and len(key_name) <= 128:
    return _extract_valid_scalar_path_leaf_norm_cached(key_name)
  return _extract_valid_scalar_path_leaf_norm_cached.__wrapped__(key_name)


def _resolve_safe_count_key_spec(key_name: str) -> tuple[int, int] | None:
  """Returns ``(max_val, max_len)`` for allowlisted count keys, else ``None``."""
  if not key_name:
    return None
  norm = _normalize_key_name(key_name)
  leaf_norm: str | None = None
  if isinstance(key_name, str) and any(
      sep in key_name for sep in (":", "/", ".")
  ):
    leaf_norm = _extract_valid_scalar_path_leaf_norm(key_name)
    if leaf_norm == "":
      parts = _KEY_SEGMENT_SEP_RE.split(key_name.strip())
      if len(parts) >= 2:
        candidate = _normalize_key_name(parts[-1])
        if candidate in _LLM_METRIC_COUNT_KEYS and all(
            bool(p)
            and not is_sensitive_key(p, is_container=False)
            and not is_sensitive_key(p, is_container=True)
            and (
                _is_valid_colon_path_segment(p)
                or _is_valid_tight_ident_path(p, require_alpha=False)
            )
            for p in parts[:-1]
        ):
          leaf_norm = candidate
    if leaf_norm:
      prefix_parts = _KEY_SEGMENT_SEP_RE.split(key_name.strip())[:-1]
      if any(
          p
          and (
              is_sensitive_key(p, is_container=False)
              or is_sensitive_key(p, is_container=True)
          )
          and _normalize_key_name(p) not in _PURE_COLON_CONTAINER_KEYS
          for p in prefix_parts
      ):
        leaf_norm = ""
  if norm in _SAFE_SMALL_COUNT_KEYS or leaf_norm in _SAFE_SMALL_COUNT_KEYS:
    return _MAX_SAFE_COUNT_VALUE, 3
  if norm in _LLM_METRIC_COUNT_KEYS or leaf_norm in _LLM_METRIC_COUNT_KEYS:
    return _MAX_LLM_METRIC_COUNT_VALUE, 8
  return None


def _is_safe_count_bool_or_null_scalar(
    key_name: str, unquoted_raw_val: str
) -> bool:
  """Returns True for unquoted bool/null literals on allowlisted count keys."""
  return bool(
      key_name
      and _resolve_safe_count_key_spec(key_name) is not None
      and unquoted_raw_val.strip().lower() in ("null", "true", "false", "none")
  )


def _is_numeric_count_scalar(key_name: str, value: Any) -> bool:
  """Returns True for small non-negative integer counts on allowlisted keys."""
  if not key_name:
    return False
  if isinstance(value, bool):
    return False
  spec = _resolve_safe_count_key_spec(key_name)
  if spec is None:
    return False
  max_val, max_len = spec
  if isinstance(value, int):
    return 0 <= value <= max_val
  if isinstance(value, (bytes, bytearray)):
    text_val = value.decode("utf-8", errors="replace").strip()
  elif isinstance(value, str):
    text_val = value.strip()
  else:
    return False
  return (
      bool(text_val)
      and len(text_val) <= max_len
      and text_val.isascii()
      and text_val.isdigit()
      and not (len(text_val) > 1 and text_val.startswith("0"))
      and int(text_val) <= max_val
  )


def _is_safe_auth_status_scalar(key_name: str, value: Any) -> bool:
  """Returns True for safe status scalars on authentication keys."""
  if not key_name:
    return False
  if isinstance(value, (bytes, bytearray)):
    text_val = value.decode("utf-8", errors="replace")
  elif isinstance(value, str):
    text_val = value
  else:
    return False
  if text_val.strip().lower() not in _SAFE_AUTH_STATUS_VALUES:
    return False
  norm = _normalize_key_name(key_name)
  if norm in (
      "authentication",
      "authentication_result",
  ) or norm.endswith(("_authentication", "_authentication_result")):
    return True
  if isinstance(key_name, str) and any(
      sep in key_name for sep in (":", "/", ".")
  ):
    leaf_norm = _extract_valid_scalar_path_leaf_norm(key_name)
    return leaf_norm in ("status", "reason", "result", "state")
  return False


def _is_sensitive_key_impl(key_name: str, is_container: bool) -> bool:
  if not key_name:
    return False
  norm = _normalize_key_name(key_name)
  if not norm:
    return False
  if not is_container and (
      norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
      or norm.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
  ):
    return False
  segments = [seg for seg in _KEY_SEGMENT_SEP_RE.split(key_name.strip()) if seg]
  if len(segments) >= 2:
    norm_tail = _normalize_key_name(segments[-1])
    if norm_tail:
      if not is_container and (
          norm_tail in _SAFE_DIAGNOSTIC_SCALAR_KEYS
          or norm_tail.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
      ):
        return False
      if _SENSITIVE_KEY_RE.search(norm):
        return True
      if (
          not is_container
          and norm_tail == "token"
          and _normalize_key_name(segments[-2]) in _SAFE_TOKEN_PREFIX_WORDS
      ):
        return False
      if _SENSITIVE_KEY_RE.search(norm_tail):
        return True
  return bool(_SENSITIVE_KEY_RE.search(norm))


@functools.lru_cache(maxsize=2048)
def _is_sensitive_key_cached(key_name: str, is_container: bool) -> bool:
  return _is_sensitive_key_impl(key_name, is_container)


def is_sensitive_key(key_name: str, *, is_container: bool = False) -> bool:
  """Returns True when a dict/field name represents a credential or secret."""
  if not key_name:
    return False
  if isinstance(key_name, str) and len(key_name) <= 128:
    return _is_sensitive_key_cached(key_name, is_container)
  return _is_sensitive_key_impl(str(key_name), is_container)


_MAX_EMBEDDED_JSON_DEPTH = 32
_MAX_COOKIE_CONT_DEPTH = 4
_MAX_EMBEDDED_JSON_SPAN = 131_072
_MAX_KV_CONTAINER_SPAN = 262_144
_MAX_EMBEDDED_JSON_DECODES = 32
_MAX_EMBEDDED_JSON_FAIL_BUDGET = 262_144
_MAX_QUOTED_NEST_DEPTH = 8
_MAX_NESTED_JSON_DECODES = 256
_MAX_NESTED_JSON_BYTES = 524_288
_NESTED_JSON_BUDGET: contextvars.ContextVar[dict[str, int] | None] = (
    contextvars.ContextVar("_NESTED_JSON_BUDGET", default=None)
)


def _find_balanced_container_end(
    text: str,
    start: int,
    *,
    allow_single_quotes: bool = False,
    allow_parens: bool = False,
    max_len: int = _MAX_EMBEDDED_JSON_SPAN,
    max_depth: int = _MAX_EMBEDDED_JSON_DEPTH,
    in_escaped_json: bool = False,
) -> tuple[int | None, int, bool]:
  """Finds balanced closing index for a container starting at ``start``.

  Returns ``(end_idx, scanned_pos, depth_exceeded)``. ``end_idx`` is exclusive
  when balanced within limits, else ``None``.
  """
  limit = min(len(text), start + max_len)
  stack: list[str] = []
  quote_char: str | None = None
  pos = start
  if in_escaped_json:
    while pos < limit:
      ch = text[pos]
      if quote_char == '\\"':
        if ch == '"':
          return None, pos, False
        if ch == "\\":
          bs = 0
          while pos + bs < limit and text[pos + bs] == "\\":
            bs += 1
          if pos + bs < limit and text[pos + bs] == '"':
            if bs % 2 == 1:
              quote_char = None
              pos += bs + 1
              continue
            return None, pos, False
          pos += bs
          continue
      elif quote_char == "'":
        if ch == '"':
          return None, pos, False
        if ch == "\\":
          bs = 0
          while pos + bs < limit and text[pos + bs] == "\\":
            bs += 1
          if pos + bs < limit and text[pos + bs] == '"':
            if bs % 2 == 1:
              pos += bs + 1
              continue
            return None, pos, False
          if pos + bs < limit and text[pos + bs] == "'":
            if bs % 2 == 1:
              return None, pos, False
            if (bs // 2) % 2 == 0:
              quote_char = None
            pos += bs + 1
            continue
          pos += bs
          continue
        if ch == "'":
          quote_char = None
          pos += 1
          continue
      else:
        if ch == '"':
          return None, pos, False
        if ch == "\\":
          bs = 0
          while pos + bs < limit and text[pos + bs] == "\\":
            bs += 1
          if pos + bs < limit and text[pos + bs] == '"':
            if bs % 2 == 0:
              return None, pos, False
            quote_char = '\\"'
            pos += bs + 1
            continue
          pos += bs
          continue
        if allow_single_quotes and ch == "'":
          quote_char = "'"
          pos += 1
          continue
        if ch == "{":
          stack.append("}")
          if len(stack) > max_depth:
            return None, pos + 1, True
        elif ch == "[":
          stack.append("]")
          if len(stack) > max_depth:
            return None, pos + 1, True
        elif allow_parens and ch == "(":
          stack.append(")")
          if len(stack) > max_depth:
            return None, pos + 1, True
        elif ch in ("}", "]") or (allow_parens and ch == ")"):
          if not stack or stack[-1] != ch:
            return None, pos + 1, False
          stack.pop()
          if not stack:
            return pos + 1, pos + 1, False
      pos += 1
    return None, pos, False
  escaped = False
  while pos < limit:
    ch = text[pos]
    if quote_char is not None:
      if escaped:
        escaped = False
      elif ch == "\\":
        escaped = True
      elif ch == quote_char:
        quote_char = None
    else:
      if ch == '"' or (allow_single_quotes and ch == "'"):
        quote_char = ch
      elif ch == "{":
        stack.append("}")
        if len(stack) > max_depth:
          return None, pos + 1, True
      elif ch == "[":
        stack.append("]")
        if len(stack) > max_depth:
          return None, pos + 1, True
      elif allow_parens and ch == "(":
        stack.append(")")
        if len(stack) > max_depth:
          return None, pos + 1, True
      elif ch in ("}", "]") or (allow_parens and ch == ")"):
        if not stack or stack[-1] != ch:
          return None, pos + 1, False
        stack.pop()
        if not stack:
          return pos + 1, pos + 1, False
    pos += 1
  return None, pos, False


_JSON_NUMERIC_ARRAY_CHARS = frozenset("[]0123456789.,-+eE \t\r\n")


class _JsonDupPairs(list):
  """Holds raw (key, value) pairs for JSON objects with duplicate raw keys."""


def _scrub_embedded_json_segments(
    text: str,
    *,
    _depth: int = 0,
    _skip_outer_budget: bool = False,
    _cookie_depth: int = 0,
) -> list[tuple[bool, str]]:
  """Scrubs balanced JSON objects/arrays embedded inside free text safely.

  Containers up to 131,072 characters (``_MAX_EMBEDDED_JSON_SPAN``) are
  parsed structurally so duplicate-key disambiguation (``a#2``) and nested
  scrubbing apply cleanly; larger or unparsed payloads fall through to the
  linear text/KV scrubber within ``_MAX_EMBEDDED_JSON_FAIL_BUDGET``.

  Returns ``(is_scrubbed_json, chunk)`` segments so callers skip re-scanning
  already-scrubbed JSON containers while still scrubbing non-container text and
  budget-exhausted tails.
  """
  if _depth >= _MAX_EMBEDDED_JSON_DEPTH or (
      "{" not in text and "[" not in text
  ):
    return [(False, text)]

  def _pairs_hook(
      pairs: list[tuple[str, Any]],
  ) -> dict[str, Any] | _JsonDupPairs:
    out_obj: dict[str, Any] = {}
    for k, v in pairs:
      if k in out_obj:
        return _JsonDupPairs(pairs)
      out_obj[k] = v
    return out_obj

  decoder = json.JSONDecoder(object_pairs_hook=_pairs_hook)
  segments: list[tuple[bool, str]] = []
  plain_start = 0
  idx = 0
  n = len(text)
  decoded_count = 0
  fail_scanned = 0
  while idx < n:
    ch = text[idx]
    if ch in "{[":
      if (
          decoded_count >= _MAX_EMBEDDED_JSON_DECODES
          or fail_scanned >= _MAX_EMBEDDED_JSON_FAIL_BUDGET
      ):
        break
      end_idx, scanned_pos, depth_exceeded = _find_balanced_container_end(
          text, idx, allow_single_quotes=False
      )
      if depth_exceeded or end_idx is None:
        fail_scanned += scanned_pos - idx
        if fail_scanned >= _MAX_EMBEDDED_JSON_FAIL_BUDGET:
          break
        idx += 1
        continue
      snippet = text[idx:end_idx]
      if snippet == "{}" or (
          ch == "[" and "{" not in snippet and '"' not in snippet
      ):
        if snippet == "{}" or set(snippet) <= _JSON_NUMERIC_ARRAY_CHARS:
          if idx > plain_start:
            segments.append((False, text[plain_start:idx]))
          segments.append((True, snippet))
          idx = end_idx
          plain_start = idx
          continue
        idx = end_idx
        continue
      if _depth >= 2 and not (_skip_outer_budget and idx == 0 and end_idx == n):
        if not _consume_nested_json_budget(
            len(snippet),
            charge=True,
            flat=(_depth == 2 and not _has_escaped_nested_json(snippet)),
        ):
          break
      try:
        parsed, local_end = decoder.raw_decode(snippet, 0)
      except (json.JSONDecodeError, RecursionError, ValueError):
        fail_scanned += len(snippet)
        if fail_scanned >= _MAX_EMBEDDED_JSON_FAIL_BUDGET:
          break
        idx += 1
        continue
      decoded_count += 1
      abs_end = idx + local_end
      if isinstance(parsed, (Mapping, list)):
        scrubbed = _scrub_data_at_depth(
            parsed,
            _depth=_depth + 1,
            scrub_keys=True,
            _cookie_depth=_cookie_depth,
        )
        if idx > plain_start:
          segments.append((False, text[plain_start:idx]))
        if scrubbed != parsed:
          emitted = json.dumps(
              scrubbed, separators=(",", ":"), ensure_ascii=False
          )
        else:
          emitted = text[idx:abs_end]
        segments.append((True, emitted))
        idx = abs_end
        plain_start = idx
        continue
      idx = abs_end
      continue
    idx += 1
  if plain_start < n:
    segments.append((False, text[plain_start:]))
  return segments


def _scan_quoted_value(
    text: str,
    quote_pos: int,
    *,
    max_len: int = _MAX_EMBEDDED_JSON_SPAN,
    in_escaped_json: bool = False,
) -> int | None:
  """Scans a quoted string literal from ``quote_pos`` within span limit."""
  n = len(text)
  if quote_pos >= n:
    return None
  quote_char = text[quote_pos]
  limit = min(n, quote_pos + max_len)
  cursor = quote_pos + 1
  if in_escaped_json and quote_char == "'":
    while cursor < limit:
      c = text[cursor]
      if c == '"':
        return None
      if c == "\\":
        bs = 0
        while cursor + bs < limit and text[cursor + bs] == "\\":
          bs += 1
        if cursor + bs < limit and text[cursor + bs] == '"':
          if bs % 2 == 1:
            cursor += bs + 1
            continue
          return None
        if cursor + bs < limit and text[cursor + bs] == "'":
          if bs % 2 == 1:
            return None
          if (bs // 2) % 2 == 0:
            return cursor + bs + 1
          cursor += bs + 1
          continue
        cursor += bs
        continue
      if c == "'":
        return cursor + 1
      cursor += 1
    return None
  escaped = False
  while cursor < limit:
    c = text[cursor]
    if escaped:
      escaped = False
    elif c == "\\":
      escaped = True
    elif c == quote_char:
      return cursor + 1
    cursor += 1
  return None


def _scan_bare_value_end(text: str, pos: int) -> int:
  """Scans a bare KV value stopping before whitespace, delimiters, or JSON \\t/\\r/\\n."""
  n = len(text)
  is_url_val = text.find("://", pos, min(n, pos + 16)) != -1
  if not is_url_val:
    m = _BARE_END_SCAN_RE.match(text, pos)
    if m is not None:
      end_p = m.end()
      if (
          end_p >= n
          or text[end_p].isspace()
          or text[end_p] in _BARE_VAL_STOP_CHARS
      ):
        return end_p
  p = pos
  while p < n and not text[p].isspace() and text[p] not in _BARE_VAL_STOP_CHARS:
    if not is_url_val and text[p] == "&" and p > pos:
      amp_m = _QUERY_PARAM_AFTER_AMP_RE.match(text, p)
      if amp_m is not None:
        param = amp_m.group("param")
        param_norm = _normalize_key_name(param)
        if param_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS or is_sensitive_key(
            param, is_container=False
        ):
          break
        if param_norm in (
            "status",
            "reason",
            "result",
            "state",
            "error",
            "code",
        ):
          val_s = amp_m.end()
          if _CRITICAL_ERROR_MARKERS_RE.match(text, val_s) is not None:
            break
          val_e = val_s
          while (
              val_e < n
              and not text[val_e].isspace()
              and text[val_e] not in ",;)}]\"'\\&"
          ):
            val_e += 1
          if text[val_s:val_e].strip().lower() in _SAFE_AUTH_STATUS_VALUES:
            break
    if text[p] == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if p + bs < n and text[p + bs] in ("t", "r", "n") and bs % 2 == 1:
        p += bs - 1
        break
      p += bs
    else:
      p += 1
  return p


def _starts_with_odd_escaped_quote(text: str, pos: int) -> bool:
  """Returns True when ``pos`` starts with an odd backslash run before a quote."""
  n = len(text)
  bs = 0
  while pos + bs < n and text[pos + bs] == "\\":
    bs += 1
  return (
      bs > 0 and bs % 2 == 1 and pos + bs < n and text[pos + bs] in ('"', "'")
  )


def _escaped_quote_mod_and_period(lead_bs: int) -> tuple[int, int, int]:
  """Returns (close_mod, period, low_zero) for an odd backslash run.

  Lowest 0-bit of lead_bs identifies the JSON escaping depth d:
  - d=1 (lead_bs=1, 5, 9, ...):  low_zero=2, close_mod=1, period=4  (skips 3, 7)
  - d=2 (lead_bs=3, 11, 19, ...): low_zero=4, close_mod=3, period=8  (skips 7, 15)
  - d=3 (lead_bs=7, 23, ...):    low_zero=8, close_mod=7, period=16 (skips 15, 31)
  Any bs with ((bs + 1) & -(bs + 1)) < low_zero is a strictly shallower
  unescaped outer closing quote (including all even bs where it equals 1).
  """
  low_zero = (lead_bs + 1) & -(lead_bs + 1)
  return low_zero - 1, low_zero * 2, low_zero


def _find_first_escaped_nl(text: str, start: int, end_limit: int) -> int:
  """Returns backslash index of the first odd-backslash \\r or \\n, or -1."""
  idx = start
  while idx < end_limit:
    bs_start = text.find("\\", idx, end_limit)
    if bs_start == -1:
      return -1
    bs_end = bs_start + 1
    while bs_end < end_limit and text[bs_end] == "\\":
      bs_end += 1
    if (
        (bs_end - bs_start) % 2 == 1
        and bs_end < end_limit
        and text[bs_end] in ("n", "r")
    ):
      return bs_end - 1
    idx = bs_end + 1
  return -1


def _is_trailing_error_boundary_tail(
    text: str,
    pos: int,
    end_limit: int,
    *,
    include_escaped_nl: bool = False,
) -> bool:
  """Returns True if ``text[pos:end_limit]`` has only whitespace/closers."""
  p = pos
  while p < end_limit:
    ch = text[p]
    if ch in (" ", "\t", "\r", "\n", "}", "]", '"', "'"):
      p += 1
      continue
    if include_escaped_nl and ch == "\\":
      bs = 0
      while p + bs < end_limit and text[p + bs] == "\\":
        bs += 1
      if (
          bs % 2 == 1
          and p + bs < end_limit
          and text[p + bs] in ("n", "r", "t", '"', "'")
      ):
        p += bs + 1
        continue
    return False
  return True


_SAFE_ERROR_LINE_PREFIX_LABELS = frozenset(
    {
        "error",
        "fatal",
        "warn",
        "warning",
        "status",
        "code",
        "reason",
        "err",
        "error_code",
        "status_code",
    }
)


def _skip_error_prefix_ws_and_quotes(
    text: str,
    pos: int,
    end: int,
    *,
    include_escaped_nl: bool,
) -> int:
  """Skips spaces, tabs, optional quotes, and escaped quote/tab tokens."""
  p = pos
  while p < end:
    ch = text[p]
    if ch in (" ", "\t", '"', "'"):
      p += 1
      continue
    if ch == "\\":
      bs = 0
      while p + bs < end and text[p + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and p + bs < end:
        nxt = text[p + bs]
        if nxt in ('"', "'") or (include_escaped_nl and nxt == "t"):
          p += bs + 1
          continue
    break
  return p


def _is_safe_error_line_prefix(
    text: str,
    prefix_start: int,
    err_start: int,
    *,
    include_escaped_nl: bool,
) -> bool:
  """Returns True if ``text[prefix_start:err_start]`` has no payload text."""
  p = _skip_error_prefix_ws_and_quotes(
      text, prefix_start, err_start, include_escaped_nl=include_escaped_nl
  )
  if p == err_start:
    return True
  label_start = p
  while (
      p < err_start
      and text[p].isascii()
      and (text[p].isalpha() or text[p] == "_")
  ):
    p += 1
  if text[label_start:p].lower() not in _SAFE_ERROR_LINE_PREFIX_LABELS:
    return False
  p = _skip_error_prefix_ws_and_quotes(
      text, p, err_start, include_escaped_nl=include_escaped_nl
  )
  if p >= err_start or text[p] not in (":", "="):
    return False
  p = _skip_error_prefix_ws_and_quotes(
      text, p + 1, err_start, include_escaped_nl=include_escaped_nl
  )
  return p == err_start


def _unterminated_quote_error_stop(
    text: str,
    start: int,
    end_limit: int,
    *,
    include_escaped_nl: bool = False,
) -> int:
  """Stops an unterminated quote before a trailing-line error marker."""
  if text.find("-----BEGIN ", start, end_limit) != -1:
    return end_limit
  best = end_limit
  nl_pos = text.find("\n", start, end_limit)
  cr_pos = text.find("\r", start, end_limit)
  if nl_pos == -1:
    first_nl = cr_pos
  elif cr_pos == -1:
    first_nl = nl_pos
  else:
    first_nl = min(nl_pos, cr_pos)
  if first_nl != -1:
    err_m = _search_valid_critical_error_marker(text, first_nl + 1, end_limit)
    if err_m is not None:
      last_nl = text.rfind("\n", first_nl, err_m.start())
      last_cr = text.rfind("\r", first_nl, err_m.start())
      cut = max(last_nl, last_cr)
      prefix_start = cut + 1
      if cut > start and text[cut] == "\n" and text[cut - 1] == "\r":
        cut -= 1
      if _is_safe_error_line_prefix(
          text,
          prefix_start,
          err_m.start(),
          include_escaped_nl=include_escaped_nl,
      ) and _is_trailing_error_boundary_tail(
          text,
          err_m.end(),
          end_limit,
          include_escaped_nl=include_escaped_nl,
      ):
        best = cut
  if include_escaped_nl:
    first_esc_nl = _find_first_escaped_nl(text, start, best)
    if first_esc_nl != -1:
      err_m = _search_valid_critical_error_marker(text, first_esc_nl + 2, best)
      if err_m is not None:
        err_start = err_m.start()
        last_esc_nl = first_esc_nl
        idx = first_esc_nl + 2
        while idx < err_start:
          nxt = _find_first_escaped_nl(text, idx, err_start)
          if nxt == -1:
            break
          last_esc_nl = nxt
          idx = nxt + 2
        orig_last_esc_nl = last_esc_nl
        prefix_start = orig_last_esc_nl + 2
        if (
            last_esc_nl >= start + 2
            and text[last_esc_nl + 1] == "n"
            and text[last_esc_nl - 1] == "r"
            and text[last_esc_nl - 2] == "\\"
            and _count_backslashes_ending_at(text, last_esc_nl - 2) % 2 == 1
        ):
          last_esc_nl -= 2
        if _is_safe_error_line_prefix(
            text, prefix_start, err_start, include_escaped_nl=True
        ) and _is_trailing_error_boundary_tail(
            text, err_m.end(), best, include_escaped_nl=True
        ):
          return last_esc_nl
  return best


def _consume_sensitive_kv_value(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> tuple[int, str] | None:
  """Consumes a quoted, escaped, container, repr, or bare value at ``pos``."""
  n = len(text)
  if pos >= n:
    return None
  ch = text[pos]
  if ch in ('"', "'"):
    end_idx = _scan_quoted_value(
        text,
        pos,
        max_len=_MAX_KV_CONTAINER_SPAN,
        in_escaped_json=in_escaped_json,
    )
    if end_idx is not None:
      close_pos = end_idx - 1
      if _quote_opens_kv_at(
          text, close_pos, escaped_dq=False, allow_semicolon_key=True
      ):
        inner = text[pos + 1 : close_pos]
        if not any(c.isalnum() for c in inner):
          return None
        return close_pos, "[REDACTED]"
      return end_idx, f"{ch}[REDACTED]{ch}"
    # Unterminated or oversized quoted value: fail closed to end of string
    # while preserving trailing-line critical error markers.
    return (
        _unterminated_quote_error_stop(
            text, pos + 1, n, include_escaped_nl=True
        ),
        "[REDACTED]",
    )
  lead_bs = 0
  while pos + lead_bs < n and text[pos + lead_bs] == "\\":
    lead_bs += 1
  if (
      lead_bs > 0
      and lead_bs % 2 == 1
      and pos + lead_bs < n
      and text[pos + lead_bs] in ('"', "'")
  ):
    q = text[pos + lead_bs]
    close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
    nl_bs = max(1, low_zero // 2)
    delim = "\\" * lead_bs + q
    limit = min(n, pos + _MAX_KV_CONTAINER_SPAN)
    cursor = pos + lead_bs + 1
    while cursor < limit:
      if text[cursor] == '"' and q == '"':
        return (
            _unterminated_quote_error_stop(
                text, pos + lead_bs + 1, cursor, include_escaped_nl=True
            ),
            "[REDACTED]",
        )
      if (
          q == "'"
          and text[cursor] == "'"
          and not (cursor + 1 < n and text[cursor + 1].isalpha())
          and _is_escaped_json_close_tail(text, cursor + 1, n, nl_bs=nl_bs)
      ):
        return cursor + 1, "[REDACTED]"
      if text[cursor] == "\\":
        bs = 0
        while cursor + bs < limit and text[cursor + bs] == "\\":
          bs += 1
        if cursor + bs < limit and text[cursor + bs] == q:
          if bs % period == close_mod:
            if q == '"' and _quote_opens_kv_at(
                text,
                cursor + bs - 1,
                escaped_dq=True,
                allow_semicolon_key=True,
            ):
              inner = text[pos + lead_bs + 1 : cursor]
              if not any(c.isalnum() for c in inner):
                return None
              return cursor, "[REDACTED]"
            return cursor + bs + 1, f"{delim}[REDACTED]{delim}"
          if ((bs + 1) & -(bs + 1)) < low_zero:
            return (
                _unterminated_quote_error_stop(
                    text,
                    pos + lead_bs + 1,
                    cursor + bs,
                    include_escaped_nl=True,
                ),
                "[REDACTED]",
            )
          cursor += bs + 1
          continue
        cursor += max(1, bs)
        continue
      cursor += 1
    if limit == n:
      return (
          _unterminated_quote_error_stop(
              text, pos + lead_bs + 1, n, include_escaped_nl=True
          ),
          "[REDACTED]",
      )
    return n, "[REDACTED]"
  if (
      lead_bs > 0
      and lead_bs % 2 == 0
      and pos + lead_bs < n
      and text[pos + lead_bs] == "'"
  ):
    if in_escaped_json and (lead_bs // 2) % 2 == 1:
      raw_lead_bs = lead_bs // 2
      close_mod, period, low_zero = _escaped_quote_mod_and_period(raw_lead_bs)
      esc_mod = 2 * close_mod
      esc_period = 2 * period
      delim = "\\" * lead_bs + "'"
      limit = min(n, pos + _MAX_KV_CONTAINER_SPAN)
      cursor = pos + lead_bs + 1
      while cursor < limit:
        if text[cursor] == '"':
          return (
              _unterminated_quote_error_stop(
                  text, pos + lead_bs + 1, cursor, include_escaped_nl=True
              ),
              "[REDACTED]",
          )
        if text[cursor] == "\\":
          bs = 0
          while cursor + bs < limit and text[cursor + bs] == "\\":
            bs += 1
          if cursor + bs < limit and text[cursor + bs] == '"':
            if bs % 2 == 1:
              cursor += bs + 1
              continue
            return (
                _unterminated_quote_error_stop(
                    text,
                    pos + lead_bs + 1,
                    cursor + bs,
                    include_escaped_nl=True,
                ),
                "[REDACTED]",
            )
          if cursor + bs < limit and text[cursor + bs] == "'":
            if bs % 2 == 1:
              return (
                  _unterminated_quote_error_stop(
                      text,
                      pos + lead_bs + 1,
                      cursor + bs,
                      include_escaped_nl=True,
                  ),
                  "[REDACTED]",
              )
            if bs % esc_period == esc_mod:
              return cursor + bs + 1, f"{delim}[REDACTED]{delim}"
            if ((bs // 2 + 1) & -(bs // 2 + 1)) < low_zero:
              return (
                  _unterminated_quote_error_stop(
                      text,
                      pos + lead_bs + 1,
                      cursor + bs,
                      include_escaped_nl=True,
                  ),
                  "[REDACTED]",
              )
            cursor += bs + 1
            continue
          cursor += max(1, bs)
          continue
        cursor += 1
      if limit == n:
        return (
            _unterminated_quote_error_stop(
                text, pos + lead_bs + 1, n, include_escaped_nl=True
            ),
            "[REDACTED]",
        )
      return n, "[REDACTED]"
    end_idx = _scan_quoted_value(
        text,
        pos + lead_bs,
        max_len=_MAX_KV_CONTAINER_SPAN,
        in_escaped_json=in_escaped_json,
    )
    if end_idx is not None:
      return end_idx, "[REDACTED]"
    return (
        _unterminated_quote_error_stop(
            text, pos + lead_bs + 1, n, include_escaped_nl=True
        ),
        "[REDACTED]",
    )
  if ch in ("{", "[", "("):
    end_idx, _, depth_exceeded = _find_balanced_container_end(
        text,
        pos,
        allow_single_quotes=True,
        allow_parens=True,
        max_len=_MAX_KV_CONTAINER_SPAN,
        in_escaped_json=in_escaped_json,
    )
    if end_idx is not None and not depth_exceeded:
      return end_idx, "[REDACTED]"
    return (
        _unterminated_quote_error_stop(
            text, pos + 1, n, include_escaped_nl=True
        ),
        "[REDACTED]",
    )
  prefix_match = _PY_STR_PREFIX_RE.match(text, pos)
  if prefix_match is not None:
    end_idx = _scan_quoted_value(
        text,
        prefix_match.end(),
        max_len=_MAX_KV_CONTAINER_SPAN,
        in_escaped_json=in_escaped_json,
    )
    if end_idx is not None:
      return end_idx, "[REDACTED]"
    return (
        _unterminated_quote_error_stop(
            text, prefix_match.end() + 1, n, include_escaped_nl=True
        ),
        "[REDACTED]",
    )
  ctor_match = _CTOR_PREFIX_RE.match(text, pos)
  if ctor_match is not None:
    end_idx, _, depth_exceeded = _find_balanced_container_end(
        text,
        ctor_match.end(),
        allow_single_quotes=True,
        allow_parens=True,
        max_len=_MAX_KV_CONTAINER_SPAN,
        in_escaped_json=in_escaped_json,
    )
    if end_idx is not None and not depth_exceeded:
      return end_idx, "[REDACTED]"
    return (
        _unterminated_quote_error_stop(
            text, pos + 1, n, include_escaped_nl=True
        ),
        "[REDACTED]",
    )
  val_end = _scan_bare_value_end(text, pos)
  if val_end > pos:
    return val_end, "[REDACTED]"
  return None


def _preceding_same_line_word(
    text: str, end_pos: int
) -> tuple[str, int] | None:
  """Returns the immediately preceding same-line word or path key and start."""
  cursor = end_pos
  if cursor <= 0 or text[cursor - 1] not in (" ", "\t"):
    return None
  while cursor > 0 and text[cursor - 1] in (" ", "\t"):
    cursor -= 1
  word_end = cursor
  if word_end <= 0 or text[word_end - 1] not in _WORD_CHARS:
    return None
  word_start = word_end
  while word_start > 0 and (word_end - word_start) <= 64:
    ch = text[word_start - 1]
    if ch in _WORD_CHARS or ch == ".":
      word_start -= 1
    elif ch == "/":
      if word_start >= 2 and text[word_start - 2] == ":":
        break
      word_start -= 1
    elif (
        ch == ":"
        and word_start < word_end
        and text[word_start] in _PATH_SEG_START_CHARS
        and word_start >= 2
        and text[word_start - 2] in _WORD_CHARS
    ):
      word_start -= 1
    else:
      break
  if (word_end - word_start) > 64:
    return None
  if word_start > 0 and text[word_start - 1] in _WORD_CHARS:
    return None
  word = text[word_start:word_end]
  if "://" in word:
    return None
  stripped = word.lstrip("./-")
  if not stripped or stripped[0] not in _WORD_START_CHARS:
    return None
  return word, word_start


def _decode_quoted_kv_key(quoted_key: str) -> str:
  """Decodes a double-quoted JSON KV key, handling standard JSON escapes."""
  try:
    decoded = json.loads(quoted_key)
    if isinstance(decoded, str):
      return decoded
  except ValueError:
    pass
  return quoted_key[1:-1].replace("\\/", "/")


def _decode_escaped_quoted_kv_key(raw_inner: str) -> str:
  """Decodes the inner text of an escaped double-quoted KV key."""
  cur = raw_inner
  for _ in range(3):
    if "\\" not in cur:
      break
    try:
      decoded = json.loads(f'"{cur}"')
      if isinstance(decoded, str) and decoded != cur:
        cur = decoded
        continue
    except ValueError:
      pass
    nxt = cur.replace("\\\\", "\\")
    if nxt == cur:
      break
    cur = nxt
  return cur.replace("\\/", "/")


def _extract_bare_kv_key(
    text: str, match: re.Match[str], *, is_container: bool = False
) -> str | None:
  """Returns the matched sensitive bare key/phrase, or ``None`` if benign."""
  bare = match.group("bare") or ""
  if not bare or (
      not bare[0].isalpha() and not any(ch.isalpha() for ch in bare)
  ):
    return None
  lower_bare = bare.lower()
  if lower_bare == "token" and not is_container:
    prev = _preceding_same_line_word(text, match.start())
    if prev is not None:
      prev_segs = [seg for seg in _KEY_SEGMENT_SEP_RE.split(prev[0]) if seg]
      if (
          prev_segs
          and not is_sensitive_key(prev[0], is_container=False)
          and _normalize_key_name(prev_segs[-1]) in _SAFE_TOKEN_PREFIX_WORDS
      ):
        return None
  if text[match.start() : match.start("bare")].startswith("/"):
    prev = _preceding_same_line_word(text, match.start())
    if prev is not None and prev[0].upper() in _HTTP_REQUEST_METHODS:
      tail_seg = bare.rstrip("/").rsplit("/", 1)[-1]
      if not is_sensitive_key(tail_seg, is_container=is_container):
        return None
      if match.group("conn").strip() == ":" and not is_container:
        val_s, nl_c = _skip_kv_whitespace(text, match.end())
        if nl_c == 0 and val_s < len(text):
          raw_tok = text[val_s : _scan_bare_value_end(text, val_s)].strip()
          if (
              _HTTP_STATUS_CODE_RE.fullmatch(raw_tok) is not None
              or raw_tok.lower() in _SAFE_AUTH_STATUS_VALUES
              or _CRITICAL_ERROR_MARKERS_RE.match(text, val_s) is not None
          ):
            return None
      return bare
  if is_sensitive_key(bare, is_container=is_container):
    return bare
  if lower_bare not in _MULTIWORD_KEY_TAIL_WORDS:
    return None

  # Allow 2-to-4 word natural-language phrases (e.g. "api key",
  # "connection string", "aws secret access key") on the same line.
  phrase = bare
  cursor = match.start()
  for _ in range(3):
    prev = _preceding_same_line_word(text, cursor)
    if prev is None:
      break
    prev_word, cursor = prev
    phrase = f"{prev_word} {phrase}"
    if is_sensitive_key(phrase, is_container=is_container):
      return phrase
  return None


def _might_contain_kv(s: str) -> bool:
  """Fast substring pre-check before recursing into quoted text."""
  if ":" in s or "=" in s:
    return True
  low = s.lower()
  if any(
      tok in low
      for tok in (
          " is ",
          " are ",
          " is\t",
          " are\t",
          "\tis",
          "\tare",
          " is\n",
          " are\n",
          "\nis",
          "\nare",
          "\\tis",
          "\\nis",
          "\\ris",
          " is\\",
          "\\tare",
          "\\nare",
          "\\rare",
          " are\\",
      )
  ):
    return True
  if s.isascii() or ("is" not in low and "are" not in low):
    return False
  # With ':' and '=' ruled out above, the bare and quoted key regexes can
  # only match through one horizontal space before is/are, so this single
  # anchored token check is equivalent and stays linear on long space runs.
  return _NON_ASCII_IS_ARE_CONN_RE.search(s) is not None


def _scan_same_line_quote_end(
    text: str, start: int, *, in_escaped_json: bool = False
) -> int | None:
  """Scans a same-line single- or double-quoted token starting at ``start``."""
  n = len(text)
  quote_char = text[start]
  p = start + 1
  if in_escaped_json and quote_char == "'":
    while p < n:
      ch = text[p]
      if ch == '"' or ch in ("\r", "\n"):
        return None
      if ch == "\\":
        bs = 0
        while p + bs < n and text[p + bs] == "\\":
          bs += 1
        if p + bs < n and text[p + bs] in ("r", "n") and bs % 2 == 1:
          return None
        if p + bs < n and text[p + bs] == '"':
          if bs % 2 == 1:
            p += bs + 1
            continue
          return None
        if p + bs < n and text[p + bs] == "'":
          if bs % 2 == 1:
            return None
          if (bs // 2) % 2 == 0:
            return p + bs + 1
          p += bs + 1
          continue
        p += bs
        continue
      if ch == "'":
        return p + 1
      p += 1
    return None
  while p < n:
    ch = text[p]
    if ch == "\\" and p + 1 < n and text[p + 1] not in ("\r", "\n"):
      p += 2
    elif ch == quote_char:
      return p + 1
    elif ch in ("\r", "\n"):
      return None
    else:
      p += 1
  return None


def _scan_same_line_escaped_dq_end(
    text: str, start: int, *, lead_bs: int = 1
) -> tuple[int | None, int, int]:
  """Scans a same-line escaped double-quoted token starting at ``start``.

  Returns ``(end_tok, stop_pos, close_start)`` where ``end_tok`` is the
  exclusive end index when closed on the same line, ``close_start`` is the
  index of the first backslash in the closing delimiter run, and ``stop_pos``
  marks where an unclosed scan terminated so unclosed runs are skipped in O(1).
  """
  close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
  n = len(text)
  p = start + 2
  while p < n:
    ch = text[p]
    if ch in ("\r", "\n"):
      return None, p, p
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if p + bs < n and text[p + bs] == '"':
        if bs % period == close_mod:
          return p + bs + 1, p + bs + 1, p
        if ((bs + 1) & -(bs + 1)) < low_zero:
          return None, p + bs, p
        p += bs + 1
      else:
        p += bs
    elif ch == '"':
      return None, p, p
    else:
      p += 1
  return None, n, n


def _count_backslashes_ending_at(text: str, pos: int) -> int:
  """Counts consecutive backslashes ending inclusively at ``pos``."""
  bs = 0
  k = pos
  while k >= 0 and text[k] == "\\":
    bs += 1
    k -= 1
  return bs


def _stripped_inner_end(raw_inner: str) -> int:
  """Returns the index in ``raw_inner`` after trailing spaces and escapes."""
  i = len(raw_inner)
  while i > 0:
    if raw_inner[i - 1] in (" ", "\t"):
      i -= 1
    elif (
        i >= 2
        and raw_inner[i - 1] in ("t", "r", "n")
        and raw_inner[i - 2] == "\\"
        and _count_backslashes_ending_at(raw_inner, i - 2) % 2 == 1
    ):
      i -= 2
    else:
      break
  return i


def _inner_ends_with_kv_connector(raw_inner: str) -> bool:
  """Returns True when ``raw_inner`` ends with a KV connector before a quote."""
  i = _stripped_inner_end(raw_inner)
  if i == 0:
    return False
  if raw_inner[i - 1] in (":", "="):
    return True
  for word in ("is", "are"):
    wlen = len(word)
    if i >= wlen and raw_inner[i - wlen : i].lower() == word:
      before = i - wlen
      if before == 0 or raw_inner[before - 1].isspace():
        return True
      if (
          before >= 2
          and raw_inner[before - 1] in ("t", "r", "n")
          and raw_inner[before - 2] == "\\"
          and _count_backslashes_ending_at(raw_inner, before - 2) % 2 == 1
      ):
        return True
  return False


def _inner_ends_with_member_sep(raw_inner: str) -> bool:
  """Returns True when ``raw_inner`` ends with a comma or closing delimiter."""
  i = _stripped_inner_end(raw_inner)
  return i > 0 and raw_inner[i - 1] in (",", "}", "]")


def _can_try_mismatched_quote_before(
    text: str,
    raw_inner: str,
    after_quote_pos: int,
    quote_open_pos: int,
    *,
    escaped_dq: bool,
    allow_error_marker_tail: bool = False,
) -> bool:
  """Returns True when text before a quote warrants a mismatched-quote scan."""
  if not _has_same_line_value_after(text, after_quote_pos):
    return (
        allow_error_marker_tail
        and _CRITICAL_ERROR_MARKERS_RE.search(raw_inner) is not None
    )
  if _inner_ends_with_kv_connector(raw_inner):
    return True
  return _inner_ends_with_member_sep(raw_inner) and _quote_opens_kv_at(
      text, quote_open_pos, escaped_dq=escaped_dq, allow_semicolon_key=True
  )


_QUOTE_KV_FAIL_UNTIL: contextvars.ContextVar[
    dict[tuple[bool, int, str, bool], int] | None
] = contextvars.ContextVar("_QUOTE_KV_FAIL_UNTIL", default=None)

_JSON_OBJ_CLOSE_CACHE: contextvars.ContextVar[
    dict[tuple[bool, int], dict[int, int]] | None
] = contextvars.ContextVar("_JSON_OBJ_CLOSE_CACHE", default=None)
_ENCLOSING_CONT_MEMO: contextvars.ContextVar[
    dict[tuple[bool, int, str, int, bool], tuple[bool, bool]] | None
] = contextvars.ContextVar("_ENCLOSING_CONT_MEMO", default=None)
_UNQUOTED_SENS_HDR_CACHE: contextvars.ContextVar[dict[int, bool] | None] = (
    contextvars.ContextVar("_UNQUOTED_SENS_HDR_CACHE", default=None)
)


def _quote_opens_kv_at(
    text: str,
    pos: int,
    *,
    escaped_dq: bool,
    allow_semicolon_key: bool = False,
    allow_eq_connector: bool = True,
) -> bool:
  """Returns True when a quote token at ``pos`` opens a quoted KV key."""
  n = len(text)
  if pos < 0 or pos >= n:
    return False
  limit = n
  fail_cache = _QUOTE_KV_FAIL_UNTIL.get()
  if escaped_dq:
    if not text.startswith('\\"', pos):
      return False
    lead_bs = _count_backslashes_ending_at(text, pos)
    if lead_bs % 2 == 0:
      return False
    close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
    fail_key = (
        True,
        close_mod,
        '"',
        allow_semicolon_key,
        allow_eq_connector,
    )
    if fail_cache is not None and pos < fail_cache.get(fail_key, -1):
      return False

    def _edq_kv_matches(
        inner: str, next_end: int, *, require_sensitive: bool = False
    ) -> bool:
      if (
          not inner
          or not inner.strip()
          or inner[0] in ";,)}]"
          or inner.rstrip().endswith("=")
      ):
        return False
      if ";" in inner:
        if not allow_semicolon_key or require_sensitive or inner[0].isspace():
          return False
        struct_m = _QUOTED_STRUCTURAL_CONN_RE.match(text, next_end)
        return struct_m is not None and struct_m.group(0).rstrip().endswith(":")
      if (
          not inner[0].isspace()
          and not require_sensitive
          and (struct_m := _QUOTED_STRUCTURAL_CONN_RE.match(text, next_end))
          is not None
          and (allow_eq_connector or struct_m.group(0).rstrip().endswith(":"))
      ):
        return True
      conn_m = _QUOTED_CONN_RE.match(text, next_end)
      if conn_m is not None and (
          allow_eq_connector or conn_m.group(0).rstrip().endswith(":")
      ):
        decoded_key = _decode_escaped_quoted_kv_key(inner)
        val_start, _ = _skip_kv_whitespace(text, conn_m.end())
        is_container = val_start < n and text[val_start] in ("{", "[", "(")
        return is_sensitive_key(decoded_key, is_container=is_container)
      return False

    first_sq_pos = -1
    p = pos + 2
    while p < limit:
      ch = text[p]
      if ch in ("\r", "\n"):
        break
      if ch == '"':
        return _edq_kv_matches(text[pos + 2 : p], p + 1)
      if ch == "'":
        if first_sq_pos == -1:
          if _edq_kv_matches(text[pos + 2 : p], p + 1, require_sensitive=True):
            return True
          first_sq_pos = p
        p += 1
        continue
      if ch == "\\":
        bs = 0
        while p + bs < limit and text[p + bs] == "\\":
          bs += 1
        if p + bs < limit and text[p + bs] == '"':
          if bs % period == close_mod or ((bs + 1) & -(bs + 1)) < low_zero:
            return _edq_kv_matches(text[pos + 2 : p], p + bs + 1)
          p += bs + 1
        elif p + bs < limit and text[p + bs] == "'":
          if first_sq_pos == -1:
            sq_key_end = p if bs % 2 == 1 else p + bs
            if _edq_kv_matches(
                text[pos + 2 : sq_key_end], p + bs + 1, require_sensitive=True
            ):
              return True
            first_sq_pos = p + bs
          p += bs + 1
          continue
        else:
          p += bs
      else:
        p += 1
    if fail_cache is not None:
      fail_stop = first_sq_pos if first_sq_pos != -1 else p
      if fail_stop > fail_cache.get(fail_key, -1):
        fail_cache[fail_key] = fail_stop
    return False
  quote_char = text[pos]
  if quote_char not in ('"', "'"):
    return False
  fail_key = (
      False,
      0,
      quote_char,
      allow_semicolon_key,
      allow_eq_connector,
  )
  if fail_cache is not None and pos < fail_cache.get(fail_key, -1):
    return False
  p = pos + 1
  while p < limit:
    ch = text[p]
    if ch == "\\" and p + 1 < limit and text[p + 1] not in ("\r", "\n"):
      p += 2
    elif ch == quote_char:
      inner = text[pos + 1 : p]
      if (
          not inner
          or not inner.strip()
          or inner[0] in ";,)}]"
          or inner.rstrip().endswith("=")
      ):
        return False
      next_end = p + 1
      if ";" in inner:
        if not allow_semicolon_key or inner[0].isspace():
          return False
        struct_m = _QUOTED_STRUCTURAL_CONN_RE.match(text, next_end)
        return struct_m is not None and struct_m.group(0).rstrip().endswith(":")
      if (
          not inner[0].isspace()
          and (struct_m := _QUOTED_STRUCTURAL_CONN_RE.match(text, next_end))
          is not None
          and (allow_eq_connector or struct_m.group(0).rstrip().endswith(":"))
      ):
        return True
      conn_m = _QUOTED_CONN_RE.match(text, next_end)
      if conn_m is not None and (
          allow_eq_connector or conn_m.group(0).rstrip().endswith(":")
      ):
        decoded_key = (
            _decode_quoted_kv_key(text[pos:next_end])
            if quote_char == '"'
            else inner
        )
        val_start, _ = _skip_kv_whitespace(text, conn_m.end())
        is_container = val_start < n and text[val_start] in ("{", "[", "(")
        return is_sensitive_key(decoded_key, is_container=is_container)
      return False
    elif ch in ("\r", "\n"):
      break
    else:
      p += 1
  if fail_cache is not None and p > fail_cache.get(fail_key, -1):
    fail_cache[fail_key] = p
  return False


def _is_json_colon_connector(conn_text: str) -> bool:
  """Returns True when ``conn_text`` is a structural JSON-style colon."""
  return _QUOTED_STRUCTURAL_CONN_RE.fullmatch(
      conn_text
  ) is not None and conn_text.endswith(":")


def _preceded_by_colon(text: str, idx: int) -> bool:
  """Returns True when skipping whitespace/escaped whitespace backward reaches ``:``."""
  while idx >= 0:
    ch = text[idx]
    if ch in (" ", "\t", "\r", "\n") or ch in _NON_ASCII_UNICODE_SPACES:
      idx -= 1
    elif (
        idx >= 1
        and ch in ("t", "r", "n")
        and text[idx - 1] == "\\"
        and _count_backslashes_ending_at(text, idx - 1) % 2 == 1
    ):
      idx -= 2
    else:
      break
  return idx >= 0 and text[idx] == ":"


def _inspect_json_context_before(
    text: str, quote_start: int
) -> tuple[bool, bool, bool]:
  """Inspects context before ``quote_start`` for JSON object & line boundaries.

  Returns ``(in_json_object, saw_newline, at_start)``. Skips an even backslash
  run directly preceding ``quote_start`` (e.g. ``{\\"password": ...}``) and
  requires a preceding ``,`` to follow a JSON member value rather than prose.
  """
  prev_idx = quote_start - 1
  if prev_idx >= 0 and text[prev_idx] == "\\":
    bs = _count_backslashes_ending_at(text, prev_idx)
    if bs % 2 == 0:
      prev_idx -= bs
  saw_newline = False
  while prev_idx >= 0:
    ch = text[prev_idx]
    if ch in (" ", "\t", "\r", "\n"):
      if ch == "\n":
        saw_newline = True
      prev_idx -= 1
    elif (
        prev_idx >= 1
        and ch in ("t", "r", "n")
        and text[prev_idx - 1] == "\\"
        and _count_backslashes_ending_at(text, prev_idx - 1) % 2 == 1
    ):
      if ch == "n":
        saw_newline = True
      prev_idx -= 2
    else:
      break
  if prev_idx < 0:
    return False, saw_newline, True
  if text[prev_idx] == "{":
    return True, saw_newline, False
  if text[prev_idx] != ",":
    return False, saw_newline, False
  before_comma = prev_idx - 1
  while before_comma >= 0:
    ch = text[before_comma]
    if ch in (" ", "\t", "\r", "\n"):
      before_comma -= 1
    elif (
        before_comma >= 1
        and ch in ("t", "r", "n")
        and text[before_comma - 1] == "\\"
        and _count_backslashes_ending_at(text, before_comma - 1) % 2 == 1
    ):
      before_comma -= 2
    else:
      break
  if before_comma < 0:
    return False, saw_newline, False
  bc = text[before_comma]
  if bc in ("}", "]"):
    return True, saw_newline, False
  if bc in ('"', "'"):
    bs_close = (
        _count_backslashes_ending_at(text, before_comma - 1)
        if before_comma > 0
        else 0
    )
    scan_min = max(0, before_comma - 256)
    if bc == '"' and bs_close % 2 == 1:
      close_low_zero = (bs_close + 1) & -(bs_close + 1)
      scan = before_comma - bs_close - 1
      while scan >= scan_min:
        if text[scan] == '"':
          bs_open = (
              _count_backslashes_ending_at(text, scan - 1) if scan > 0 else 0
          )
          if ((bs_open + 1) & -(bs_open + 1)) == close_low_zero:
            return (
                _preceded_by_colon(text, scan - bs_open - 1),
                saw_newline,
                False,
            )
          scan = scan - bs_open - 1
        else:
          scan -= 1
      return True, saw_newline, False
    scan = before_comma - 1
    while scan >= scan_min:
      if text[scan] == bc:
        bs_open = (
            _count_backslashes_ending_at(text, scan - 1) if scan > 0 else 0
        )
        if bs_open % 2 == 0:
          return (
              _preceded_by_colon(text, scan - bs_open - 1),
              saw_newline,
              False,
          )
        scan = scan - bs_open - 1
      else:
        scan -= 1
    return True, saw_newline, False
  if bc.isdigit():
    num_min = max(0, before_comma - 64)
    num_start = before_comma
    while num_start > num_min and text[num_start - 1] in "0123456789.eE+-":
      num_start -= 1
    if num_start > 0 and (
        text[num_start - 1].isalnum() or text[num_start - 1] == "_"
    ):
      return False, saw_newline, False
    return _preceded_by_colon(text, num_start - 1), saw_newline, False
  for lit in ("true", "false", "null"):
    lit_len = len(lit)
    lit_start = before_comma + 1 - lit_len
    if (
        lit_start >= 0
        and text[lit_start : before_comma + 1] == lit
        and (
            lit_start == 0
            or not (text[lit_start - 1].isalnum() or text[lit_start - 1] == "_")
        )
    ):
      return _preceded_by_colon(text, lit_start - 1), saw_newline, False
  return False, saw_newline, False


def _is_in_json_object_before(text: str, quote_start: int) -> bool:
  """Returns True when ``quote_start`` opens a JSON object member."""
  in_json_object, _, _ = _inspect_json_context_before(text, quote_start)
  return in_json_object


def _scan_mismatched_quote_key_kv(
    text: str, inner_start: int
) -> tuple[int, int, re.Match[str]] | None:
  """Scans a same-line key up to the first quote delimiter and KV connector.

  Returns ``(close_end, close_start, conn_m)`` when a valid non-empty key ends
  at a quote (optionally preceded by an odd backslash run) followed immediately
  by a KV connector, else ``None``. Never scans past the first quote delimiter.
  """
  n = len(text)
  p = inner_start
  while p < n:
    ch = text[p]
    if ch in ("\r", "\n", ";"):
      return None
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if p + bs < n and text[p + bs] in ('"', "'"):
        close_start = p if bs % 2 == 1 else p + bs
        close_end = p + bs + 1
        stripped = text[inner_start:close_start].strip()
        if (
            not stripped
            or stripped[0] in ",)}]"
            or stripped.rstrip().endswith("=")
        ):
          return None
        conn_m = _QUOTED_CONN_RE.match(text, close_end)
        return (close_end, close_start, conn_m) if conn_m is not None else None
      p += bs
      continue
    if ch in ('"', "'"):
      close_start = p
      close_end = p + 1
      stripped = text[inner_start:close_start].strip()
      if (
          not stripped
          or stripped[0] in ",)}]"
          or stripped.rstrip().endswith("=")
      ):
        return None
      conn_m = _QUOTED_CONN_RE.match(text, close_end)
      return (close_end, close_start, conn_m) if conn_m is not None else None
    p += 1
  return None


_HTML_SAFE_JSON_UNICODE_CODES = frozenset((0x26, 0x3C, 0x3E))


def _unescape_json_u00_codes(text: str, *, html_safe_only: bool = False) -> str:
  """Unescapes odd-backslash ``\\u00XX`` sequences in O(N)."""
  pos = text.find("\\u00")
  if pos == -1:
    return text
  n = len(text)
  out: list[str] = []
  emit_idx = 0
  idx = pos
  while idx != -1:
    if idx + 6 <= n:
      h1 = text[idx + 4]
      h2 = text[idx + 5]
      if "2" <= h1 <= "7" and h2 in "0123456789abcdefABCDEF":
        code = int(text[idx + 4 : idx + 6], 16)
        if html_safe_only:
          allowed = code in _HTML_SAFE_JSON_UNICODE_CODES
        else:
          allowed = 0x20 <= code <= 0x7E and code not in (0x22, 0x5C)
        if allowed and _count_backslashes_ending_at(text, idx) % 2 == 1:
          out.append(text[emit_idx:idx])
          out.append(chr(code))
          emit_idx = idx + 6
          idx = text.find("\\u00", idx + 6)
          continue
    idx = text.find("\\u00", idx + 4)
  if not out:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


def _unescape_safe_ascii_unicode_escapes(text: str) -> str:
  """Unescapes odd-backslash safe ASCII ``\\u0020``-``\\u007e`` escapes."""
  return _unescape_json_u00_codes(text, html_safe_only=False)


def _unescape_safe_fallback_json_escapes(text: str) -> str:
  """Unescapes odd-backslash HTML-safe ``\\u00XX`` and ``\\/`` in O(N)."""
  out = _unescape_json_u00_codes(text, html_safe_only=True)
  pos = out.find("\\/")
  if pos == -1:
    return out
  out_parts: list[str] = []
  emit_idx = 0
  idx = pos
  while idx != -1:
    if _count_backslashes_ending_at(out, idx) % 2 == 1:
      out_parts.append(out[emit_idx:idx])
      out_parts.append("/")
      emit_idx = idx + 2
    idx = out.find("\\/", idx + 2)
  if not out_parts:
    return out
  out_parts.append(out[emit_idx:])
  return "".join(out_parts)


def _might_contain_secret_or_kv(s: str) -> bool:
  """Fast substring check for KV connectors, containers, unicode, or tokens."""
  if _might_contain_kv(s) or "{" in s or "[" in s or "\\u" in s:
    return True
  low = s.lower()
  if "eyj" in low and "." in s:
    return True
  return any(
      tok in low
      for tok in (
          "bearer",
          "basic",
          "ya29.",
          "aiza",
          "sk-",
          "ghp_",
          "gho_",
          "ghu_",
          "ghs_",
          "ghr_",
          "github_pat_",
          "private key",
      )
  )


_MAX_FLAT_JSON_DECODES = 2048
_DOUBLE_ESC_UNICODE_RE = re.compile(r"\\\\u[0-9a-fA-F]{4}")
_DOUBLE_ESC_CTRL_RE = re.compile(r"(?<!\\)(?:\\\\)+[nrtbf/']")
_SINGLE_ESC_CTRL_RE = re.compile(r"(?<!\\)(?:\\\\)*\\[bf]")
_DISALLOWED_UNICODE_ESC_RE = re.compile(r"\\u(?!00(?:26|3[cCeE]))")
_JSON_SURROGATE_PAIR_RE = re.compile(
    r"(?<!\\)(?P<prefix>(?:\\\\)*)"
    r"(?P<core>\\u(?P<hi>[dD][89aAbB][0-9a-fA-F]{2})"
    r"\\u(?P<lo>[dD][c-fC-F][0-9a-fA-F]{2}))"
)
_SURROGATE_SCAN_BOUNDARY_CHARS = tuple(
    chr(code) for code in range(0xE000, 0xE010)
)

_UNICODE_HWS_HEX_ALT = "|".join(
    f"{ord(c):04x}" for c in sorted(_NON_ASCII_UNICODE_HWS)
)
_UNICODE_LINE_SEP_HEX_ALT = "2028|2029"
_LITERAL_UNICODE_HWS_CLASS = "".join(
    re.escape(c) for c in sorted(_NON_ASCII_UNICODE_HWS)
)
_PEM_HEADER_HWS_RE = (
    rf"(?:[ {_LITERAL_UNICODE_HWS_CLASS}]|"
    rf"(?<!\\)(?:\\\\)*\\u(?i:{_UNICODE_HWS_HEX_ALT}))"
)
_PEM_HEADER_UNICODE_HWS_RE = re.compile(
    rf"-----(?:BEGIN|END)(?:[A-Z0-9]|{_PEM_HEADER_HWS_RE})*"
    rf"PRIVATE{_PEM_HEADER_HWS_RE}+KEY-----"
)
_PEM_HEADER_ESCAPED_HWS_RE = re.compile(
    rf"(?<!\\)(?:\\\\)*\\u(?:{_UNICODE_HWS_HEX_ALT})",
    re.IGNORECASE,
)
_PEM_NESTED_SCAN_HWS_RE = (
    rf"(?:[ {_LITERAL_UNICODE_HWS_CLASS}]|" rf"\\+u(?i:{_UNICODE_HWS_HEX_ALT}))"
)
_PEM_NESTED_HEADER_SCAN_HWS_RE = re.compile(
    rf"-----(?:BEGIN|END)(?:[A-Z0-9]|{_PEM_NESTED_SCAN_HWS_RE})*"
    rf"PRIVATE{_PEM_NESTED_SCAN_HWS_RE}+KEY-----"
)
_PEM_NESTED_ESCAPED_SCAN_HWS_RE = re.compile(
    rf"\\+u(?:{_UNICODE_HWS_HEX_ALT})", re.IGNORECASE
)
_ESCAPED_OR_LITERAL_UNICODE_SPACE_RE = re.compile(
    rf"(?<!\\)(?P<lbs>\\*)(?:"
    rf"(?P<lit_hws>[{_LITERAL_UNICODE_HWS_CLASS}])|"
    rf"(?P<lit_ls>[\u2028\u2029])|"
    rf"u(?:(?P<esc_hws>{_UNICODE_HWS_HEX_ALT})|"
    rf"(?P<esc_ls>{_UNICODE_LINE_SEP_HEX_ALT})))",
    re.IGNORECASE,
)
_SINGLE_BS_ESCAPED_HWS_RE = re.compile(
    rf"\\u(?:{_UNICODE_HWS_HEX_ALT})", re.IGNORECASE
)


def _normalize_pem_header_unicode_spaces(text: str) -> str:
  """Normalizes horizontal-space runs within private-key PEM headers."""
  if "-----BEGIN" not in text and "-----END" not in text:
    return text
  if text.isascii() and "\\u" not in text and "  " not in text:
    return text

  def normalize_header(match: re.Match[str]) -> str:
    header = match.group(0).translate(_NON_ASCII_HWS_TO_SPACE_TABLE)

    def normalize_escape(escape: re.Match[str]) -> str:
      escaped = escape.group(0)
      slash_count = len(escaped) - 5
      return ("\\" * (slash_count - 1)) + " "

    header = _PEM_HEADER_ESCAPED_HWS_RE.sub(normalize_escape, header)
    return re.sub(r" +", " ", header)

  return _PEM_HEADER_UNICODE_HWS_RE.sub(normalize_header, text)


def _pem_header_scan_view(text: str) -> str:
  """Returns an offset-preserving PEM header view for nested JSON scans."""

  def normalize_header(match: re.Match[str]) -> str:
    original = match.group(0)
    adjacent_escape_depths: set[int] = set()
    after = match.end()
    while after < len(text) and text[after] == "\\":
      after += 1
    if after < len(text) and text[after] in ("r", "n"):
      adjacent_escape_depths.add(after - match.end())
    before = match.start() - 1
    if before >= 0 and text[before] in ("r", "n"):
      slash_end = before
      before -= 1
      while before >= 0 and text[before] == "\\":
        before -= 1
      adjacent_escape_depths.add(slash_end - before - 1)
    escape_depths = {
        len(escape.group(0)) - 5
        for escape in _PEM_NESTED_ESCAPED_SCAN_HWS_RE.finditer(original)
    }
    if any(
        depth % 2 == 0 and depth not in adjacent_escape_depths
        for depth in escape_depths
    ):
      return original
    header = original.translate(_NON_ASCII_HWS_TO_SPACE_TABLE)
    header = _PEM_NESTED_ESCAPED_SCAN_HWS_RE.sub(" ", header)
    header = re.sub(r" +", " ", header)
    if (
        _PEM_BEGIN_RE.fullmatch(header) is None
        and _PEM_END_RE.fullmatch(header) is None
    ):
      return original
    padding = len(original) - len(header)
    marker = "-----BEGIN" if header.startswith("-----BEGIN") else "-----END"
    insert_at = len(marker)
    return header[:insert_at] + (" " * padding) + header[insert_at:]

  if "-----BEGIN" not in text and "-----END" not in text:
    return text
  return _PEM_NESTED_HEADER_SCAN_HWS_RE.sub(normalize_header, text)


def _normalize_single_layer_unicode_spaces_with_meta(
    raw_inner: str, *, preserve_hws: bool = False
) -> tuple[str, bool]:
  """Normalizes Zs -> ' ' and odd-bs Zl/Zp -> literal Zl/Zp; returns (text, smuggled)."""
  if raw_inner.isascii():
    if "\\u" not in raw_inner and "\\U" not in raw_inner:
      return raw_inner, False
    if not preserve_hws and "\\\\" not in raw_inner and "\\U" not in raw_inner:
      out = (
          raw_inner.replace("\\u00a0", " ")
          .replace("\\u2028", "\u2028")
          .replace("\\u2029", "\u2029")
      )
      if "\\u" in out:
        out = _SINGLE_BS_ESCAPED_HWS_RE.sub(" ", out)
      return out, False
  smuggled = False

  def _replace_match(m: re.Match[str]) -> str:
    nonlocal smuggled
    lbs, lit_hws, lit_ls, esc_hws, esc_ls = m.groups()
    n_lbs = len(lbs)
    if esc_hws is not None:
      if n_lbs & 1:
        if preserve_hws:
          ch = chr(int(esc_hws, 16))
          return ch if n_lbs == 1 else lbs[:-1] + ch
        return " " if n_lbs == 1 else lbs[:-1] + " "
      return m.group(0)
    if esc_ls is not None:
      if n_lbs & 1:
        sep = "\u2028" if esc_ls == "2028" else "\u2029"
        return sep if n_lbs == 1 else lbs[:-1] + sep
      return m.group(0)
    if lit_hws is not None:
      if n_lbs & 1:
        smuggled = True
      return lbs + (lit_hws if preserve_hws else " ")
    if n_lbs & 1:
      smuggled = True
    return m.group(0)

  out = _ESCAPED_OR_LITERAL_UNICODE_SPACE_RE.sub(_replace_match, raw_inner)
  return out, smuggled


def _normalize_single_layer_unicode_spaces(raw_inner: str) -> str:
  """Normalizes literal/odd-bs Zs -> ' ' and odd-bs Zl/Zp -> literal Zl/Zp."""
  return _normalize_single_layer_unicode_spaces_with_meta(raw_inner)[0]


def _has_escaped_nested_json(text: str) -> bool:
  """Returns True when text still carries multi-layer JSON string escapes."""
  return (
      r'\\"' in text
      or r"\\/" in text
      or (r"\\u" in text and _DOUBLE_ESC_UNICODE_RE.search(text) is not None)
      or (r"\\" in text and _DOUBLE_ESC_CTRL_RE.search(text) is not None)
  )


def _has_disallowed_fallback_escapes(text: str) -> bool:
  """Returns True when fallback text has escapes that must fail closed."""
  disallowed_pair = False

  def replace_surrogate_pair(match: re.Match[str]) -> str:
    nonlocal disallowed_pair
    hi = int(match.group("hi"), 16)
    lo = int(match.group("lo"), 16)
    codepoint = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
    if not is_safe_fallback_supplementary_codepoint(codepoint):
      disallowed_pair = True
    return match.group("prefix") + " "

  unicode_probe = (
      _JSON_SURROGATE_PAIR_RE.sub(replace_surrogate_pair, text)
      if "\\u" in text
      else text
  )
  surrogate_view = _surrogate_pair_boundary_scan_view(text)
  split_sensitive_kv = (
      surrogate_view is not None
      and bool(surrogate_view[2])
      and _surrogate_pair_splits_sensitive_kv(
          surrogate_view[0], surrogate_view[2]
      )
  )
  return (
      disallowed_pair
      or split_sensitive_kv
      or _has_escaped_nested_json(text)
      or ("\\" in text and _SINGLE_ESC_CTRL_RE.search(text) is not None)
      or (
          "\\u" in unicode_probe
          and _DISALLOWED_UNICODE_ESC_RE.search(unicode_probe) is not None
      )
      or has_disallowed_fallback_non_ascii_char(text)
  )


def _surrogate_pair_boundary_scan_view(
    text: str,
) -> tuple[str, tuple[str, ...], str] | None:
  """Masks safe single-layer surrogate pairs for secret-label scanning."""
  if "\\u" not in text:
    return text, (), ""
  matches = tuple(_JSON_SURROGATE_PAIR_RE.finditer(text))
  if not matches:
    return text, (), ""
  safe_matches = tuple(
      match
      for match in matches
      if is_safe_fallback_supplementary_codepoint(
          0x10000
          + ((int(match.group("hi"), 16) - 0xD800) << 10)
          + (int(match.group("lo"), 16) - 0xDC00)
      )
  )
  if not safe_matches:
    return text, (), ""
  boundary_char = next(
      (char for char in _SURROGATE_SCAN_BOUNDARY_CHARS if char not in text),
      None,
  )
  if boundary_char is None:
    return None
  originals: list[str] = []

  def replace_pair(match: re.Match[str]) -> str:
    hi = int(match.group("hi"), 16)
    lo = int(match.group("lo"), 16)
    codepoint = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
    if not is_safe_fallback_supplementary_codepoint(codepoint):
      return match.group(0)
    original = match.group("core")
    originals.append(original)
    return match.group("prefix") + boundary_char * len(original)

  scan_text = _JSON_SURROGATE_PAIR_RE.sub(replace_pair, text)
  return scan_text, tuple(originals), boundary_char


def _has_safe_surrogate_marker(text: str) -> bool:
  """Returns whether text has a raw or escaped safe supplementary marker."""
  for char in text:
    if ord(char) > 0xFFFF and is_safe_fallback_supplementary_codepoint(
        ord(char)
    ):
      return True
  for match in _JSON_SURROGATE_PAIR_RE.finditer(text):
    codepoint = (
        0x10000
        + ((int(match.group("hi"), 16) - 0xD800) << 10)
        + (int(match.group("lo"), 16) - 0xDC00)
    )
    if is_safe_fallback_supplementary_codepoint(codepoint):
      return True
  return False


def _restore_surrogate_pair_scan_view(
    text: str, originals: Sequence[str], boundary_char: str
) -> str | None:
  """Restores surviving masks and drops masks consumed by a redaction."""
  if not originals:
    return text
  remaining_boundary_chars = text.count(boundary_char)
  if remaining_boundary_chars == 0:
    return text
  if remaining_boundary_chars != sum(len(original) for original in originals):
    return None
  out: list[str] = []
  emit_idx = 0
  search_pos = 0
  for original in originals:
    boundary = boundary_char * len(original)
    boundary_pos = text.find(boundary, search_pos)
    if boundary_pos == -1:
      return None
    out.append(text[emit_idx:boundary_pos])
    out.append(original)
    emit_idx = boundary_pos + len(boundary)
    search_pos = emit_idx
  out.append(text[emit_idx:])
  return "".join(out)


def _surrogate_json_string_contexts(
    text: str, positions: Sequence[int]
) -> dict[int, int]:
  """Returns enclosing JSON-string openers for sorted positions in O(N)."""
  targets = sorted(set(positions))
  if not targets:
    return {}
  contexts: dict[int, int] = {}
  target_idx = 0
  json_quote = -1
  last_structural = -1
  slash_run = 0
  limit = targets[-1]
  for pos, char in enumerate(text):
    while target_idx < len(targets) and targets[target_idx] == pos:
      contexts[pos] = json_quote
      target_idx += 1
    if pos > limit:
      break
    if char in "\r\n\u2028\u2029":
      json_quote = -1
      last_structural = -1
      slash_run = 0
      continue
    if char == "\\":
      slash_run += 1
      continue
    escaped = bool(slash_run % 2)
    slash_run = 0
    if char == '"' and not escaped:
      if json_quote != -1:
        json_quote = -1
        last_structural = pos
      elif last_structural == -1 or text[last_structural] in ":[,{":
        json_quote = pos
      else:
        last_structural = pos
    elif json_quote == -1 and char not in " \t":
      last_structural = pos
  while target_idx < len(targets):
    contexts[targets[target_idx]] = json_quote
    target_idx += 1
  return contexts


def _surrogate_record_end(
    text: str,
    start: int,
    *,
    json_quote: int | None = None,
    stop: int | None = None,
) -> int:
  """Returns the end of one logical line or enclosing JSON string member."""
  n = len(text) if stop is None else min(len(text), stop)
  if json_quote is None:
    json_quote = _surrogate_json_string_contexts(text, (start,)).get(start, -1)
  if json_quote != -1:
    pos = start
    while pos < n:
      if text[pos] in "\r\n\u2028\u2029":
        return pos
      if text[pos] == "\\":
        run_start = pos
        while pos < n and text[pos] == "\\":
          pos += 1
        if pos < n and text[pos] in "\r\n\u2028\u2029":
          return pos
        if pos < n and (pos - run_start) % 2:
          pos += 1
        continue
      if text[pos] == '"':
        return pos
      pos += 1
    return n
  pos = start
  while pos < n:
    char = text[pos]
    if char in "\r\n\u2028\u2029":
      return pos
    if char == "\\":
      run_start = pos
      while pos < n and text[pos] == "\\":
        pos += 1
      if pos < n and text[pos] in "\r\n\u2028\u2029":
        return pos
      if pos < n and (pos - run_start) % 2 and text[pos] in "rn":
        return run_start
      if pos < n and (pos - run_start) % 2:
        pos += 1
      continue
    pos += 1
  return n


def _surrogate_next_record_start(text: str, record_end: int) -> int | None:
  """Advances over the raw or escaped break found by the record scanner."""
  n = len(text)
  if record_end >= n:
    return None
  if text.startswith("\r\n", record_end):
    return record_end + 2
  if text[record_end] in "\r\n\u2028\u2029":
    return record_end + 1
  if text[record_end] != "\\":
    return None
  run_end = record_end
  while run_end < n and text[run_end] == "\\":
    run_end += 1
  if (run_end - record_end) % 2 == 0 or run_end >= n:
    return None
  if text[run_end] not in "rn":
    return None
  next_start = run_end + 1
  if (
      text[run_end] == "r"
      and next_start + 1 < n
      and text[next_start] == "\\"
      and text[next_start + 1] == "n"
  ):
    next_start += 2
  return next_start


def _scrub_surrogate_json_property_records(
    text: str,
    *,
    depth: int,
    fallback_hops: int = 0,
    cookie_depth: int = 0,
) -> str:
  """Scrubs full sensitive JSON values when a property contains an emoji."""
  if text.isascii() and "\\u" not in text:
    return text
  container_spans: list[tuple[int, int]] = []
  scan_pos = 0
  while scan_pos < len(text):
    line_end = scan_pos
    while line_end < len(text) and text[line_end] not in "\r\n\u2028\u2029":
      line_end += 1
    line = text[scan_pos:line_end]
    positions = [
        idx
        for idx, char in enumerate(line)
        if ord(char) > 0xFFFF
        and is_safe_fallback_supplementary_codepoint(ord(char))
    ]
    positions.extend(
        match.start("core") for match in _JSON_SURROGATE_PAIR_RE.finditer(line)
    )
    contexts = _surrogate_json_string_contexts(line, positions)
    quote_ends: dict[int, int] = {}
    checked_quotes: set[int] = set()
    for marker_pos in positions:
      quote = contexts.get(marker_pos, -1)
      if quote == -1 or quote in checked_quotes:
        continue
      checked_quotes.add(quote)
      quote_end = quote_ends.get(quote)
      if quote_end is None:
        quote_end = _surrogate_record_end(line, marker_pos, json_quote=quote)
        quote_ends[quote] = quote_end
      follower = quote_end + 1
      while follower < len(line) and line[follower] in " \t":
        follower += 1
      if follower >= len(line) or line[follower] != ":":
        continue
      try:
        key = json.loads('"' + line[quote + 1 : quote_end] + '"')
      except (json.JSONDecodeError, UnicodeDecodeError):
        continue
      if not isinstance(key, str) or not is_sensitive_key(key):
        continue
      val_start = scan_pos + follower + 1
      while val_start < len(text) and text[val_start] in " \t\r\n":
        val_start += 1
      if val_start >= len(text) or text[val_start] not in "[{":
        continue
      val_end, _, _ = _find_balanced_container_end(
          text,
          val_start,
          max_len=_MAX_KV_CONTAINER_SPAN,
      )
      if val_end is not None and text[val_start + 1 : val_end - 1].strip():
        container_spans.append((val_start, val_end))
      break
    scan_pos = line_end + 1
    if line_end < len(text) and text[line_end : line_end + 2] == "\r\n":
      scan_pos += 1
  if container_spans:
    parts: list[str] = []
    emit_idx = 0
    for start, end in container_spans:
      if start < emit_idx:
        continue
      parts.extend((text[emit_idx:start], '"[REDACTED]"'))
      emit_idx = end
    parts.append(text[emit_idx:])
    text = "".join(parts)
  out: list[str] = []
  pos = 0
  n = len(text)
  while pos < n:
    line_end = pos
    while line_end < n and text[line_end] not in "\r\n\u2028\u2029":
      line_end += 1
    next_pos = line_end
    if next_pos < n:
      next_pos += 1
      if text[line_end] == "\r" and next_pos < n and text[next_pos] == "\n":
        next_pos += 1
    line = text[pos:line_end]
    positions = [
        idx
        for idx, char in enumerate(line)
        if ord(char) > 0xFFFF
        and is_safe_fallback_supplementary_codepoint(ord(char))
    ]
    positions.extend(
        match.start("core") for match in _JSON_SURROGATE_PAIR_RE.finditer(line)
    )
    scrub_line = False
    if positions:
      contexts = _surrogate_json_string_contexts(line, positions)
      quote_ends: dict[int, int] = {}
      for marker_pos in positions:
        quote = contexts.get(marker_pos, -1)
        if quote == -1:
          continue
        quote_end = quote_ends.get(quote)
        if quote_end is None:
          quote_end = _surrogate_record_end(line, marker_pos, json_quote=quote)
          quote_ends[quote] = quote_end
        follower = quote_end + 1
        while follower < len(line) and line[follower] in " \t":
          follower += 1
        if follower >= len(line) or line[follower] != ":":
          continue
        raw_key = line[quote + 1 : quote_end]
        try:
          key = json.loads('"' + raw_key + '"')
        except (json.JSONDecodeError, UnicodeDecodeError):
          continue
        if isinstance(key, str) and is_sensitive_key(key):
          scrub_line = True
          break
    if scrub_line:
      line = _scrub_sensitive_kv_in_text(
          line,
          _depth=depth,
          fallback_hops=fallback_hops,
          _cookie_depth=cookie_depth,
      )
    out.append(line)
    out.append(text[line_end:next_pos])
    pos = next_pos
  return "".join(out)


def _surrogate_sensitive_label_start(
    text: str,
    mask_start: int,
    mask_end: int,
    marker: str,
    *,
    json_quote: int = -1,
) -> int | None:
  """Returns a bounded sensitive label touched by one surrogate mask."""
  limit = min(len(text), mask_end + _MAX_SURROGATE_SPLIT_LABEL_CHARS)
  record_end = _surrogate_record_end(
      text, mask_end, json_quote=json_quote, stop=limit
  )
  limit = min(record_end, limit)
  connector_starts: set[int] = set()
  connector_window = text[mask_end:limit].lower()
  for needle in (":", "=", " is", " are"):
    pos = connector_window.find(needle)
    if pos != -1:
      connector_starts.add(mask_end + pos)
  floor = max(0, mask_start - _MAX_SURROGATE_SPLIT_LABEL_CHARS)
  saw_connector = False
  for key_end in sorted(connector_starts):
    connector = _QUOTED_CONN_RE.match(text, key_end, limit)
    if connector is None:
      continue
    saw_connector = True
    starts = [floor]
    for pos in range(floor, mask_start):
      if text[pos] in "\r\n\"'[{(,;=:":
        starts.append(pos + 1)
      elif pos > floor and text[pos - 1].isspace() and not text[pos].isspace():
        starts.append(pos)
    for key_start in reversed(starts[-8:]):
      candidate = text[key_start:key_end].replace(marker, "").strip(" \t")
      if candidate and (
          _is_anchored_sensitive_scheme_label(candidate)
          or _normalize_key_name(candidate) == "session_id"
      ):
        val_start, _ = _skip_kv_whitespace(text, connector.end())
        record_end = _surrogate_record_end(
            text, connector.end(), json_quote=json_quote
        )
        if val_start >= record_end:
          return None
        return (
            key_start
            + len(text[key_start:key_end])
            - len(text[key_start:key_end].lstrip(" \t"))
        )
  bounded_label = text[floor:mask_start]
  if (
      saw_connector
      and floor > 0
      and text[floor - 1] in _WORD_CHARS
      and any(char.isspace() for char in bounded_label)
      and not any(char in bounded_label for char in "\r\n\"'[{(,;=:")
      and (
          is_sensitive_key(bounded_label.strip(" \t"))
          or "        " in bounded_label
      )
  ):
    return floor
  return None


_SURROGATE_AUTH_SCHEME_RE = re.compile(
    r"Authorization[ \t]*:[ \t]*(?:Bearer|Basic|Token)[ \t]+",
    re.IGNORECASE,
)
_SURROGATE_SCHEME_RE = re.compile(
    r"(?P<auth>Authorization[ \t]*:[ \t]*)?"
    r"(?P<scheme>Bearer|Basic|Token)[ \t]+"
    r"(?P<token>[^\s\"',;)}\]\\]+)",
    re.IGNORECASE,
)


def _surrogate_scheme_start(
    text: str, mask_start: int, mask_end: int, marker: str
) -> int | None:
  """Returns a credential scheme whose token contains one surrogate mask."""
  floor = max(0, mask_start - 192)
  window_end = min(len(text), mask_end + 192)
  window = text[floor:window_end]
  marker_offset = mask_start - floor
  window_lower = window.lower()
  if not any(
      scheme in window_lower
      for scheme in ("authorization", "bearer", "basic", "token", "-----begin")
  ):
    return None
  auth_matches = tuple(
      _SURROGATE_AUTH_SCHEME_RE.finditer(window, 0, marker_offset + 1)
  )
  if auth_matches:
    auth_match = auth_matches[-1]
    between = window[auth_match.end() : marker_offset]
    if not any(char in between for char in "\r\n\u2028\u2029\"',;"):
      return floor + auth_match.start()
  for match in _SURROGATE_SCHEME_RE.finditer(window):
    token_start, token_end = match.span("token")
    if not (token_start <= marker_offset < token_end):
      continue
    token = match.group("token").replace(marker, "")
    if match.group("auth") is not None:
      return floor + match.start()
    if match.group("scheme").lower() in ("bearer", "basic") and len(token) >= 6:
      return floor + match.start("scheme")
  pem_start = window.rfind("-----BEGIN", 0, marker_offset + 1)
  if pem_start != -1:
    between = window[pem_start + len("-----BEGIN") : marker_offset]
    if len(between) <= 64 and "\n" not in between and "\r" not in between:
      return floor + pem_start
  return None


def _resolved_authorization_value_end(
    text: str, value_start: int, record_end: int
) -> int | None:
  """Returns a full raw/escaped Authorization span beginning in this record."""
  search_end = record_end
  for _ in range(4):
    next_start = _surrogate_next_record_start(text, search_end)
    if next_start is None:
      break
    search_end = _surrogate_record_end(text, next_start)
    if text[next_start:search_end].strip(" \t"):
      break
  candidates: list[int] = []
  rules = (
      (_SECRET_RULES[0][0], _redact_authorization_scheme_match),
      (
          _ESCAPED_JSON_SECRET_RULES[0][0],
          _redact_escaped_authorization_scheme_match,
      ),
  )
  for pattern, replacement in rules:
    for match in pattern.finditer(text, value_start, search_end):
      if replacement(match) != match.group(0):
        candidates.append(match.end())
  return max(candidates, default=None)


def _surrogate_starts_diagnostic_record(text: str, start: int) -> bool:
  """Returns whether one following record starts an unrelated diagnostic."""
  end = _surrogate_record_end(text, start)
  return (
      _SCHEME_SAFE_FOLLOWING_RECORD_RE.match(text[start:end].lstrip(" \t"))
      is not None
  )


def _surrogate_label_value_end(
    text: str,
    mask_end: int,
    record_end: int,
    *,
    json_quote: int,
) -> int:
  """Extends a touched label over one quoted or wrapped credential value."""

  def quoted_end(close_end: int) -> int:
    suffix = text[close_end:record_end]
    if not suffix.strip(" \t"):
      return close_end
    stripped = suffix.lstrip(" \t")
    diagnostic = _SCHEME_SAFE_FOLLOWING_ASSIGNMENT_RE.match(stripped)
    if diagnostic is not None and not stripped[diagnostic.end() :].strip(
        " \t,;)}]"
    ):
      return close_end
    return record_end

  limit = min(len(text), mask_end + _MAX_SURROGATE_SPLIT_LABEL_CHARS)
  connector: re.Match[str] | None = None
  for pos in range(mask_end, limit):
    if text[pos] in ":=":
      connector = _QUOTED_CONN_RE.match(text, pos, limit)
      break
    if text.startswith((" is", " are"), pos):
      connector = _QUOTED_CONN_RE.match(text, pos, limit)
      break
    if text[pos] in "\r\n\u2028\u2029":
      break
  if connector is None:
    return record_end
  val_start, _ = _skip_kv_whitespace(text, connector.end())
  if val_start >= len(text):
    return record_end
  if "authorization" in text[val_start:record_end].lower():
    authorization_end = _resolved_authorization_value_end(
        text, val_start, record_end
    )
    if authorization_end is not None:
      return authorization_end
  if text[val_start] in "\"'":
    quote = text[val_start]
    pos = val_start + 1
    scan_limit = record_end if json_quote != -1 else len(text)
    while pos < scan_limit:
      if text[pos] in "\r\n\u2028\u2029":
        next_start = _surrogate_next_record_start(text, pos)
        if next_start is not None and _surrogate_starts_diagnostic_record(
            text, next_start
        ):
          return record_end
        pos = next_start if next_start is not None else pos + 1
        continue
      if text[pos] == "\\":
        next_start = _surrogate_next_record_start(text, pos)
        if next_start is not None:
          if _surrogate_starts_diagnostic_record(text, next_start):
            return record_end
          pos = next_start
          continue
        run_start = pos
        while pos < scan_limit and text[pos] == "\\":
          pos += 1
        if pos < scan_limit and (pos - run_start) % 2:
          pos += 1
        continue
      if text[pos] == quote:
        if pos + 1 < scan_limit and text[pos + 1] in _WORD_CHARS:
          pos += 1
          continue
        return quoted_end(pos + 1)
      pos += 1
    return record_end
  if text.startswith(r"\"", val_start):
    pos = val_start + 2
    scan_limit = record_end if json_quote != -1 else len(text)
    while pos < scan_limit:
      if text[pos] in "\r\n\u2028\u2029":
        next_start = _surrogate_next_record_start(text, pos)
        if next_start is not None and _surrogate_starts_diagnostic_record(
            text, next_start
        ):
          return record_end
        pos = next_start if next_start is not None else pos + 1
        continue
      if text[pos] == "\\":
        next_start = _surrogate_next_record_start(text, pos)
        if next_start is not None:
          if _surrogate_starts_diagnostic_record(text, next_start):
            return record_end
          pos = next_start
          continue
      if text.startswith(r"\"", pos):
        slash_start = pos
        while slash_start > val_start and text[slash_start - 1] == "\\":
          slash_start -= 1
        if (pos - slash_start) % 4 == 0:
          return quoted_end(pos + 2)
      pos += 1
    return record_end
  scheme = text[val_start:record_end].strip(" \t").lower()
  if scheme not in ("bearer", "basic", "token") or record_end >= len(text):
    return record_end
  next_end = record_end
  for _ in range(4):
    next_start = _surrogate_next_record_start(text, next_end)
    if next_start is None:
      return next_end
    next_end = _surrogate_record_end(text, next_start, json_quote=json_quote)
    candidate = text[next_start:next_end].strip(" \t")
    if not candidate:
      continue
    if (
        _SCHEME_SAFE_FOLLOWING_RECORD_RE.match(candidate) is not None
        or _CRITICAL_ERROR_MARKERS_RE.search(candidate) is not None
        or re.fullmatch(_RAW_SCHEME_TOKEN_RE, candidate) is None
    ):
      return record_end
    return next_end
  return next_end


def _surrogate_credential_scope(
    text: str,
    mask_start: int,
    mask_end: int,
    marker: str,
    *,
    json_quote: int = -1,
) -> tuple[int, int] | None:
  """Returns the record scope for a credential touched by a surrogate."""
  label_start = _surrogate_sensitive_label_start(
      text,
      mask_start,
      mask_end,
      marker,
      json_quote=json_quote,
  )
  start = label_start
  scheme_start = _surrogate_scheme_start(text, mask_start, mask_end, marker)
  if start is None or (scheme_start is not None and scheme_start < start):
    start = scheme_start
  if start is None:
    return None
  record_end = _surrogate_record_end(text, mask_end, json_quote=json_quote)
  if label_start is None or start != label_start:
    return start, record_end
  return start, _surrogate_label_value_end(
      text,
      mask_end,
      record_end,
      json_quote=json_quote,
  )


def _redact_masked_surrogate_credentials(
    text: str, originals: Sequence[str], marker: str
) -> tuple[str, tuple[str, ...]]:
  """Redacts touched credential records and keeps unrelated mask metadata."""
  if not marker or not originals:
    return text, tuple(originals)
  located: list[tuple[int, int, str]] = []
  search_pos = 0
  for original in originals:
    boundary = marker * len(original)
    pos = text.find(boundary, search_pos)
    if pos == -1:
      return "[REDACTED]", ()
    located.append((pos, pos + len(boundary), original))
    search_pos = pos + len(boundary)
  spans: list[tuple[int, int]] = []
  skip_until = -1
  contexts = _surrogate_json_string_contexts(
      text, tuple(mask_start for mask_start, _, _ in located)
  )
  for mask_start, mask_end, _ in located:
    if mask_start < skip_until:
      continue
    scope = _surrogate_credential_scope(
        text,
        mask_start,
        mask_end,
        marker,
        json_quote=contexts.get(mask_start, -1),
    )
    if scope is None:
      continue
    if spans and scope[0] <= spans[-1][1]:
      spans[-1] = (spans[-1][0], max(spans[-1][1], scope[1]))
    else:
      spans.append(scope)
    skip_until = spans[-1][1]
  if not spans:
    return text, tuple(originals)
  kept_list: list[str] = []
  span_idx = 0
  for mask_start, _, original in located:
    while span_idx < len(spans) and spans[span_idx][1] <= mask_start:
      span_idx += 1
    if span_idx >= len(spans) or mask_start < spans[span_idx][0]:
      kept_list.append(original)
  kept = tuple(kept_list)
  out: list[str] = []
  emit_idx = 0
  for start, end in spans:
    out.extend((text[emit_idx:start], "[REDACTED]"))
    emit_idx = end
  out.append(text[emit_idx:])
  return "".join(out), kept


def _redact_raw_surrogate_credentials(text: str) -> str:
  """Applies record-scoped surrogate credential handling to raw emoji."""
  if text.isascii():
    return text
  spans: list[tuple[int, int]] = []
  skip_until = -1
  positions = tuple(
      pos
      for pos, char in enumerate(text)
      if ord(char) > 0xFFFF
      and is_safe_fallback_supplementary_codepoint(ord(char))
  )
  contexts = _surrogate_json_string_contexts(text, positions)
  for pos in positions:
    if pos < skip_until:
      continue
    char = text[pos]
    scope = _surrogate_credential_scope(
        text,
        pos,
        pos + 1,
        char,
        json_quote=contexts.get(pos, -1),
    )
    if scope is None:
      continue
    if spans and scope[0] <= spans[-1][1]:
      spans[-1] = (spans[-1][0], max(spans[-1][1], scope[1]))
    else:
      spans.append(scope)
    skip_until = spans[-1][1]
  if not spans:
    return text
  out: list[str] = []
  emit_idx = 0
  for start, end in spans:
    out.extend((text[emit_idx:start], "[REDACTED]"))
    emit_idx = end
  out.append(text[emit_idx:])
  return "".join(out)


def _walk_back_sensitive_spaced_label(
    text: str, key_start: int, key_end: int
) -> int:
  """Returns the start of a bounded sensitive label ending at key_end."""
  label_start = key_start
  window_start = max(0, key_start - 128)
  probe_start = key_start
  for _ in range(3):
    if probe_start <= window_start:
      break
    space_end = probe_start
    while probe_start > window_start and text[probe_start - 1] in " \t":
      probe_start -= 1
    if probe_start == space_end:
      break
    word_end = probe_start
    while probe_start > window_start and text[probe_start - 1] in _WORD_CHARS:
      probe_start -= 1
    if probe_start == word_end:
      break
    if is_sensitive_key(text[probe_start:key_end]):
      label_start = probe_start
  return label_start


_MAX_SURROGATE_SPLIT_LABEL_CHARS = 128


def _sensitive_label_span_before_mask(
    text: str, mask_start: int
) -> tuple[int, int] | None:
  """Returns one bounded sensitive label immediately before a scan mask."""
  key_end = mask_start
  while key_end and text[key_end - 1] in " \t":
    key_end -= 1
  key_start = key_end
  scan_floor = max(0, key_end - _MAX_SURROGATE_SPLIT_LABEL_CHARS)
  while key_start > scan_floor and text[key_start - 1] in _WORD_CHARS:
    key_start -= 1
  if key_start > 0 and text[key_start - 1] in _WORD_CHARS:
    return None
  label_start = _walk_back_sensitive_spaced_label(text, key_start, key_end)
  if (
      label_start >= key_end
      or key_end - label_start > _MAX_SURROGATE_SPLIT_LABEL_CHARS
      or not is_sensitive_key(text[label_start:key_end])
  ):
    return None
  return label_start, key_end


def _label_before_mask_exceeds_bound(text: str, mask_start: int) -> bool:
  """Returns whether the word before a mask crosses the label scan bound."""
  key_end = mask_start
  while key_end and text[key_end - 1] in " \t":
    key_end -= 1
  scan_floor = max(0, key_end - _MAX_SURROGATE_SPLIT_LABEL_CHARS)
  key_start = key_end
  while key_start > scan_floor and text[key_start - 1] in _WORD_CHARS:
    key_start -= 1
  return key_start > 0 and text[key_start - 1] in _WORD_CHARS


def _surrogate_split_connector(
    text: str, mask_end: int
) -> tuple[int, str, int, int] | None:
  """Returns a bounded connector and value start after an emoji scan mask."""
  connector = _QUOTED_CONN_RE.match(text, mask_end)
  if connector is None:
    return None
  conn_text = connector.group(0)
  val_start, nl_count = _skip_kv_whitespace(text, connector.end())
  return connector.start(), conn_text, val_start, nl_count


def _surrogate_pair_splits_sensitive_kv(text: str, boundary_char: str) -> bool:
  """Returns True when a scan mask separates a sensitive key and connector."""
  search_pos = 0
  n = len(text)
  while True:
    mask_start = text.find(boundary_char, search_pos)
    if mask_start == -1:
      return False
    mask_end = mask_start + 1
    while mask_end < n and text[mask_end] == boundary_char:
      mask_end += 1
    if _surrogate_split_connector(text, mask_end) is not None and (
        _sensitive_label_span_before_mask(text, mask_start) is not None
        or _label_before_mask_exceeds_bound(text, mask_start)
    ):
      return True
    search_pos = mask_end


def _surrogate_pair_precedes_sensitive_kv(
    text: str, boundary_char: str
) -> bool:
  """Returns True when a scan mask is glued to a sensitive key + connector."""
  search_pos = 0
  n = len(text)
  while True:
    mask_start = text.find(boundary_char, search_pos)
    if mask_start == -1:
      return False
    key_start = mask_start + 1
    while key_start < n and text[key_start] == boundary_char:
      key_start += 1
    while key_start < n and text[key_start] in " \t":
      key_start += 1
    key_end = key_start
    while key_end < n and text[key_end] in _WORD_CHARS:
      key_end += 1
    conn_pos = key_end
    while conn_pos < n and text[conn_pos] in " \t":
      conn_pos += 1
    if (
        key_start < key_end
        and conn_pos < n
        and text[conn_pos] in ":="
        and is_sensitive_key(text[key_start:key_end])
    ):
      return True
    search_pos = key_start


def _consume_nested_json_budget(
    span_len: int, *, charge: bool = True, flat: bool = False
) -> bool:
  """Charges a nested JSON decode against the per-call budget."""
  if span_len > _MAX_NESTED_JSON_BYTES:
    return False
  if not charge:
    return True
  budget = _NESTED_JSON_BUDGET.get()
  if budget is None:
    return True
  if budget["bytes"] + span_len > _MAX_NESTED_JSON_BYTES:
    return False
  if flat:
    flat_decodes = budget.get("flat_decodes", 0)
    if flat_decodes >= _MAX_FLAT_JSON_DECODES:
      return False
    budget["flat_decodes"] = flat_decodes + 1
  else:
    if budget["decodes"] >= _MAX_NESTED_JSON_DECODES:
      return False
    budget["decodes"] += 1
  budget["bytes"] += span_len
  return True


def _fail_closed_if_nested_json(
    raw_val: str, *, allow_single_layer: bool = False
) -> str:
  """Redacts unexamined nested escaped JSON or secret-like payloads."""
  if allow_single_layer:
    if _has_disallowed_fallback_escapes(raw_val):
      return "[REDACTED]"
    return raw_val
  if (
      '\\"' in raw_val
      or "\\u" in raw_val
      or (
          "\\" in raw_val
          and (
              "{" in raw_val
              or "[" in raw_val
              or _might_contain_secret_or_kv(raw_val)
          )
      )
  ):
    return "[REDACTED]"
  return raw_val


def _scrub_unescaped_fallback(
    raw_inner: str,
    *,
    depth: int,
    fallback_hops: int = 0,
    fail_closed_escapes: bool = True,
) -> str:
  """Scrubs unescaped inner plaintext when decode depth or budget is hit."""
  if fail_closed_escapes:
    work_inner = raw_inner
    smuggled_ws = False
  elif "-----BEGIN" not in raw_inner and "-----END" not in raw_inner:
    work_inner, smuggled_ws = _normalize_single_layer_unicode_spaces_with_meta(
        raw_inner
    )
  else:
    pem_inner, smuggled_ws = _normalize_single_layer_unicode_spaces_with_meta(
        raw_inner, preserve_hws=True
    )
    if smuggled_ws or _has_escaped_nested_json(pem_inner):
      return "[REDACTED]"
    pem_inner = _normalize_pem_header_unicode_spaces(pem_inner)
    pem_inner = _unescape_safe_fallback_json_escapes(pem_inner)
    if "-----BEGIN" in pem_inner:
      pem_inner = _scrub_json_array_pem_spans(pem_inner)
    if "-----BEGIN" in pem_inner:
      pem_inner = _scrub_complete_pem_blocks(pem_inner)
    if "-----BEGIN" in pem_inner:
      pem_inner = _scrub_truncated_pem_lines_fallback(pem_inner)
    work_inner = (
        pem_inner
        if pem_inner.isascii()
        else pem_inner.translate(_NON_ASCII_HWS_TO_SPACE_TABLE)
    )
  if smuggled_ws or (
      _fail_closed_if_nested_json(
          work_inner, allow_single_layer=not fail_closed_escapes
      )
      != work_inner
  ):
    return "[REDACTED]"
  out = _unescape_safe_fallback_json_escapes(work_inner)
  if "-----BEGIN" in out:
    out = _scrub_json_array_pem_spans(out)
  if "-----BEGIN" in out:
    out = _scrub_complete_pem_blocks(out)
  if "-----BEGIN" in out and _has_safe_surrogate_marker(out):
    out = _scrub_truncated_pem_lines_fallback(out)
  if fallback_hops < 4:
    out = _scrub_surrogate_json_property_records(
        out,
        depth=depth + 1,
        fallback_hops=fallback_hops + 1,
    )
  out = _redact_raw_surrogate_credentials(out)
  surrogate_view = _surrogate_pair_boundary_scan_view(out)
  if surrogate_view is None:
    return "[REDACTED]"
  out, surrogate_originals, surrogate_boundary_char = surrogate_view
  out, surrogate_originals = _redact_masked_surrogate_credentials(
      out, surrogate_originals, surrogate_boundary_char
  )
  out = _apply_escaped_json_secret_rules(
      out, protected_char=surrogate_boundary_char
  )
  if out is None:
    return "[REDACTED]"
  if fallback_hops < 4 and _might_contain_kv(out):
    out = _scrub_sensitive_kv_in_text(
        out,
        _depth=depth + 1,
        fallback_hops=fallback_hops + 1,
        allow_nested_decode=False,
        in_escaped_json=True,
        protected_char=surrogate_boundary_char,
    )
  elif fallback_hops >= 4 and _might_contain_secret_or_kv(out):
    return "[REDACTED]"
  restored = _restore_surrogate_pair_scan_view(
      out, surrogate_originals, surrogate_boundary_char
  )
  if restored is None:
    return "[REDACTED]"
  out = restored
  if "-----BEGIN" in out:
    out = _scrub_complete_pem_blocks(out)
  if "-----BEGIN" in out:
    out = _scrub_truncated_pem_lines_fallback(out)
  if (
      depth >= _MAX_EMBEDDED_JSON_DEPTH + 4
      and _fail_closed_if_nested_json(out) != out
  ):
    return "[REDACTED]"
  if not fail_closed_escapes and ("\u2028" in out or "\u2029" in out):
    out = out.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
  return out


def _raw_quote_lacks_json_termination(text: str, after_quote: int) -> bool:
  """Returns whether a raw quote is followed by non-JSON value structure."""
  pos = after_quote
  while pos < len(text) and text[pos] in " \t\r\n":
    pos += 1
  return pos < len(text) and text[pos] not in ",}]"


def _scrub_quoted_inner(
    raw_inner: str,
    *,
    quote_kind: str,
    depth: int,
    lead_bs: int = 1,
    fallback_hops: int = 0,
    allow_nested_decode: bool = True,
    in_escaped_json: bool = False,
    pem_truncated_at_raw_quote: bool = False,
    _cookie_depth: int = 0,
) -> str:
  """Scrubs inner text of a quoted or escaped-quoted token at bounded depth."""
  if depth >= _MAX_QUOTED_NEST_DEPTH:
    return _scrub_unescaped_fallback(
        raw_inner,
        depth=depth,
        fallback_hops=fallback_hops,
        fail_closed_escapes=True,
    )
  if not allow_nested_decode:
    if _has_disallowed_fallback_escapes(raw_inner):
      return "[REDACTED]"
    if _might_contain_kv(raw_inner):
      if fallback_hops >= 4:
        return "[REDACTED]"
      return _scrub_sensitive_kv_in_text(
          raw_inner,
          _depth=depth + 1,
          fallback_hops=fallback_hops + 1,
          allow_nested_decode=False,
          in_escaped_json=True,
          _cookie_depth=_cookie_depth,
      )
    return raw_inner
  has_escape = "\\" in raw_inner
  needs_decode = "\\u" in raw_inner or (
      has_escape and _might_contain_secret_or_kv(raw_inner)
  )
  if quote_kind == '"' and needs_decode:
    if len(raw_inner) > _MAX_NESTED_JSON_BYTES:
      return _scrub_unescaped_fallback(
          raw_inner,
          depth=depth,
          fallback_hops=fallback_hops,
          fail_closed_escapes=False,
      )
    try:
      decoded_str = json.loads('"' + raw_inner + '"')
    except ValueError:
      decoded_str = None
    if isinstance(decoded_str, str):
      is_flat_leaf = not _has_escaped_nested_json(decoded_str)
      if not _consume_nested_json_budget(
          len(raw_inner), charge=(depth >= 1), flat=is_flat_leaf
      ):
        return _scrub_unescaped_fallback(
            raw_inner,
            depth=depth,
            fallback_hops=fallback_hops,
            fail_closed_escapes=False,
        )
      scrub_target = (
          decoded_str + '"' if pem_truncated_at_raw_quote else decoded_str
      )
      scrubbed_target = _scrub_text_at_depth(
          scrub_target,
          _depth=depth + 1,
          _skip_outer_budget=True,
          _cookie_depth=_cookie_depth,
      )
      if pem_truncated_at_raw_quote:
        if not scrubbed_target.endswith('"'):
          return "[REDACTED]"
        scrubbed_decoded = scrubbed_target[:-1]
      else:
        scrubbed_decoded = scrubbed_target
      if scrubbed_decoded != decoded_str:
        return json.dumps(scrubbed_decoded, ensure_ascii=raw_inner.isascii())[
            1:-1
        ]
      return raw_inner
  elif (
      quote_kind == '\\"' and lead_bs >= 1 and lead_bs % 2 == 1 and needs_decode
  ):
    max_layers = _MAX_QUOTED_NEST_DEPTH
    layers: list[str] = [raw_inner]
    cur = raw_inner
    budget_exhausted = False
    layer_idx = 0
    for layer_idx in range(max_layers):
      if layer_idx > 0 and "\\" not in cur:
        break
      if len(cur) > _MAX_NESTED_JSON_BYTES:
        budget_exhausted = True
        break
      if layer_idx >= 1:
        if not _consume_nested_json_budget(len(cur), charge=True, flat=False):
          budget_exhausted = True
          break
      try:
        nxt = json.loads('"' + cur + '"')
      except ValueError:
        break
      if not isinstance(nxt, str) or nxt == cur:
        break
      if layer_idx == 0:
        is_flat_leaf = not _has_escaped_nested_json(nxt)
        if not _consume_nested_json_budget(
            len(cur), charge=(depth >= 1), flat=is_flat_leaf
        ):
          budget_exhausted = True
          break
      layers.append(nxt)
      cur = nxt
    if budget_exhausted:
      multi_layer = lead_bs > 1 or layer_idx >= 1
      return _scrub_unescaped_fallback(
          raw_inner,
          depth=depth,
          fallback_hops=fallback_hops,
          fail_closed_escapes=multi_layer,
      )
    if len(layers) > max_layers:
      try:
        extra = json.loads('"' + cur + '"')
      except ValueError:
        extra = None
      if isinstance(extra, str) and extra != cur:
        return _scrub_unescaped_fallback(
            raw_inner,
            depth=depth,
            fallback_hops=fallback_hops,
            fail_closed_escapes=True,
        )
    if len(layers) > 1:
      scrub_target = cur + '"' if pem_truncated_at_raw_quote else cur
      scrubbed_decoded = _scrub_text_at_depth(
          scrub_target,
          _depth=depth + 1,
          _skip_outer_budget=True,
          _cookie_depth=_cookie_depth,
      )
      if pem_truncated_at_raw_quote:
        if not scrubbed_decoded.endswith('"'):
          return "[REDACTED]"
        scrubbed_decoded = scrubbed_decoded[:-1]
      if scrubbed_decoded != cur:
        reencoded = scrubbed_decoded
        ascii_only = raw_inner.isascii()
        for _ in range(len(layers) - 1):
          reencoded = json.dumps(reencoded, ensure_ascii=ascii_only)[1:-1]
        return reencoded
      return raw_inner
  if _might_contain_kv(raw_inner):
    return _scrub_sensitive_kv_in_text(
        raw_inner,
        _depth=depth + 1,
        fallback_hops=fallback_hops,
        allow_nested_decode=allow_nested_decode,
        in_escaped_json=in_escaped_json,
        _cookie_depth=_cookie_depth,
    )
  return raw_inner


def _inspect_quoted_kv_token(
    text: str,
    start: int,
    end_tok: int,
    conn_m: re.Match[str],
    *,
    quote_kind: str,
    depth: int,
    close_start: int | None = None,
    lead_bs: int = 1,
    skip_inner_scrub: bool = False,
    fallback_hops: int = 0,
    allow_nested_decode: bool = True,
    in_escaped_json: bool = False,
    _cookie_depth: int = 0,
) -> tuple[str, str, int, int, bool, bool]:
  """Inspects a quoted KV key token followed by a connector match.

  Returns ``(decoded_key, emitted_key, val_start, nl_count, is_sensitive_outer,
  in_json_object)``.
  """
  n = len(text)
  if quote_kind == '\\"':
    inner_end = close_start if close_start is not None else end_tok - 2
    raw_inner = text[start + 2 : inner_end]
    closing_delim = text[inner_end:end_tok]
    decoded_key = _decode_escaped_quoted_kv_key(raw_inner)
    quote_start = start - lead_bs + 1
  else:
    raw_inner = text[start + 1 : end_tok - 1]
    closing_delim = quote_kind
    decoded_key = (
        _decode_quoted_kv_key(text[start:end_tok])
        if quote_kind == '"'
        else raw_inner
    )
    quote_start = start
  if skip_inner_scrub:
    scrubbed_inner = raw_inner
  else:
    scrubbed_inner = _scrub_quoted_inner(
        raw_inner,
        quote_kind=quote_kind,
        depth=depth,
        lead_bs=lead_bs,
        fallback_hops=fallback_hops,
        allow_nested_decode=allow_nested_decode,
        in_escaped_json=in_escaped_json,
        _cookie_depth=_cookie_depth,
    )
  inner_changed = scrubbed_inner != raw_inner
  emitted_key = quote_kind + scrubbed_inner + closing_delim
  val_start, nl_count = _skip_kv_whitespace(text, conn_m.end())
  next_char = text[val_start] if val_start < n else ""
  is_container = next_char in ("{", "[", "(")
  outer_is_structured_or_quoted = next_char in (
      '"',
      "'",
      "{",
      "[",
      "(",
  ) or _starts_with_odd_escaped_quote(text, val_start)
  in_json_object, saw_newline, at_start = _inspect_json_context_before(
      text, quote_start
  )
  at_key_boundary = at_start or saw_newline or in_json_object
  should_check_outer = (
      not inner_changed or outer_is_structured_or_quoted or at_key_boundary
  )
  is_sensitive_outer = should_check_outer and is_sensitive_key(
      decoded_key, is_container=is_container
  )
  return (
      decoded_key,
      emitted_key,
      val_start,
      nl_count,
      is_sensitive_outer,
      in_json_object,
  )


def _is_quoted_header_value_prose(
    text: str, conn_text: str, val_start: int
) -> bool:
  """Returns True when a quoted ``is``/``are`` header is followed by prose."""
  if ":" in conn_text or "=" in conn_text:
    return False
  n = len(text)
  if val_start >= n:
    return True
  ch = text[val_start]
  if ch in ('"', "'", "{", "[", "(") or _starts_with_odd_escaped_quote(
      text, val_start
  ):
    return False
  val_end = _scan_bare_value_end(text, val_start)
  next_word = text[val_start:val_end].rstrip(".,!?").lower()
  return next_word in _PROSE_PREDICATE_WORDS


def _has_colon_value_sep(text: str, pos: int) -> bool:
  """Returns True when ``pos`` begins whitespace, quote, container, or escape."""
  n = len(text)
  return (
      pos >= n
      or text[pos].isspace()
      or text[pos] in ('"', "'", "{", "[", "(")
      or _PY_STR_PREFIX_RE.match(text, pos) is not None
      or _starts_with_odd_escaped_quote(text, pos)
      or (
          text[pos] == "\\" and pos + 1 < n and text[pos + 1] in ("t", "r", "n")
      )
  )


def _is_canonical_colon_key_segment_impl(
    prev_seg: str,
    seg_bare: str,
    allow_suffix: bool,
    container_seg: str,
) -> bool:
  if not seg_bare:
    return False
  if "/" in seg_bare or "." in seg_bare:
    parts = [p for p in _KEY_SEGMENT_SEP_RE.split(seg_bare) if p]
    if len(parts) >= 2 and all(
        _is_namespace_colon_segment(p, allow_upper=p.isupper())
        for p in parts[:-1]
    ):
      return _is_canonical_colon_key_segment(
          parts[-2], parts[-1], allow_suffix=True, container_seg=container_seg
      )
    return False
  if any(ch.isdigit() for ch in seg_bare):
    seg_norm = _normalize_key_name(seg_bare)
    if seg_norm in _COLON_CHAIN_CONTAINER_KEYS and (
        seg_bare.islower() or seg_bare.isupper()
    ):
      return True
    if not allow_suffix or ("_" not in seg_bare and "-" not in seg_bare):
      return False
    if not seg_norm:
      return False
    is_uniform_case = seg_bare.islower() or seg_bare.isupper()
    is_lower_camel = seg_bare[0].islower()
    if not (is_uniform_case or is_lower_camel):
      return False
    for suffix in _CANONICAL_SENSITIVE_KEY_SUFFIXES:
      if seg_norm.endswith(suffix):
        prefix_norm = seg_norm[: -len(suffix)]
        if prefix_norm and _is_namespace_colon_segment(
            prefix_norm, allow_upper=False
        ):
          return True
    return False
  seg_norm = _normalize_key_name(seg_bare)
  if not seg_norm:
    return False
  is_uniform_case = seg_bare.islower() or seg_bare.isupper()
  is_lower_camel = seg_bare[0].islower()
  if seg_norm in _COMPOUND_SENSITIVE_KEY_TAILS:
    prev_norm = _normalize_key_name(prev_seg)
    cont_norm = _normalize_key_name(container_seg) if container_seg else ""
    if (
        prev_norm
        and _SENSITIVE_KEY_RE.fullmatch(f"{prev_norm}_{seg_norm}") is not None
    ) or (
        cont_norm
        and _SENSITIVE_KEY_RE.fullmatch(f"{cont_norm}_{seg_norm}") is not None
    ):
      is_title_compound = all(
          not part or (part[0].isupper() and part[1:].islower())
          for part in _KEY_SEP_RE.split(seg_bare.replace("_", " "))
      )
      if is_uniform_case or is_lower_camel or is_title_compound:
        return True
  if not (is_uniform_case or is_lower_camel):
    return False
  if seg_norm in _CANONICAL_SENSITIVE_KEY_EXACT:
    return True
  if allow_suffix and seg_norm.endswith(_CANONICAL_SENSITIVE_KEY_SUFFIXES):
    return True
  return False


@functools.lru_cache(maxsize=2048)
def _is_canonical_colon_key_segment_cached(
    prev_seg: str,
    seg_bare: str,
    allow_suffix: bool,
    container_seg: str,
) -> bool:
  return _is_canonical_colon_key_segment_impl(
      prev_seg, seg_bare, allow_suffix, container_seg
  )


def _is_canonical_colon_key_segment(
    prev_seg: str,
    seg_bare: str,
    *,
    allow_suffix: bool = False,
    container_seg: str = "",
) -> bool:
  """Returns True when ``seg_bare`` is a canonical config key name (not a password)."""
  if (
      len(prev_seg) <= 128
      and len(seg_bare) <= 128
      and len(container_seg) <= 128
  ):
    return _is_canonical_colon_key_segment_cached(
        prev_seg, seg_bare, allow_suffix, container_seg
    )
  return _is_canonical_colon_key_segment_impl(
      prev_seg, seg_bare, allow_suffix, container_seg
  )


def _extract_container_colon_head_impl(bare: str) -> str:
  tail = bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
  if _normalize_key_name(tail) in _COLON_CHAIN_CONTAINER_KEYS:
    return tail
  if "/" in bare or "." in bare:
    segs = [s for s in _KEY_SEGMENT_SEP_RE.split(bare) if s]
    for idx in range(len(segs) - 1, -1, -1):
      seg = segs[idx]
      if _normalize_key_name(seg) in _COLON_CHAIN_CONTAINER_KEYS:
        return seg if idx < len(segs) - 1 else ""
      if is_sensitive_key(
          seg, is_container=False
      ) or not _is_namespace_colon_segment(seg, allow_upper=seg.isupper()):
        return ""
  return ""


@functools.lru_cache(maxsize=2048)
def _extract_container_colon_head_cached(bare: str) -> str:
  return _extract_container_colon_head_impl(bare)


def _extract_container_colon_head(bare: str) -> str:
  """Returns the active container key token in ``bare``, or empty string."""
  if isinstance(bare, str) and len(bare) <= 128:
    return _extract_container_colon_head_cached(bare)
  return _extract_container_colon_head_impl(bare)


def _has_eq_value(
    text: str, pos: int, *, allow_nl_header_check: bool = True
) -> bool:
  """Returns True when ``=`` at ``pos`` is followed by a non-empty value."""
  n = len(text)
  if pos >= n or text[pos] in ",;)}]=":
    return False
  if not text[pos].isspace() and text[pos] != "\\":
    return True
  val_start, nl_count = _skip_kv_whitespace(text, pos)
  if val_start >= n or text[val_start] in ",;)}]" or nl_count >= 2:
    return False
  if nl_count == 0:
    return True
  next_ch = text[val_start]
  if next_ch in ('"', "'", "{", "[", "(") or _starts_with_odd_escaped_quote(
      text, val_start
  ):
    return True
  if _BARE_KV_RE.match(text, val_start) is not None:
    return False
  if not allow_nl_header_check:
    return True
  return not _is_sensitive_header_at(
      text, val_start, allow_mismatched_quote=False, allow_eq_nl_check=False
  )


def _is_valid_tight_ident_path(
    seg: str,
    *,
    max_len: int = 64,
    require_alpha: bool = True,
) -> bool:
  """Returns True for a valid identifier or ``.``/``/``-delimited path seg."""
  if (
      not seg
      or len(seg) > max_len
      or seg.startswith((".", "/"))
      or seg.endswith((".", "/"))
  ):
    return False
  parts = re.split(r"[./]", seg)
  for part in parts:
    if (
        not part
        or not (part[0].isalnum() or part[0] == "_")
        or not all(c.isalnum() or c in "_-" for c in part)
    ):
      return False
  return (not require_alpha) or any(ch.isalpha() for ch in parts[-1])


def _is_explicit_container_eq_leaf(
    seg_bare: str,
    seg_conn: str,
    text: str,
    seg_end: int,
    prev_norm: str = "",
    *,
    allow_nl_header_check: bool = True,
) -> bool:
  """Returns True for an explicit ``=`` leaf assignment under a container key."""
  del prev_norm
  if seg_conn.strip() != "=" or not _has_eq_value(
      text, seg_end, allow_nl_header_check=allow_nl_header_check
  ):
    return False
  if not _is_valid_tight_ident_path(seg_bare, max_len=128):
    return False
  seg_norm = _normalize_key_name(seg_bare)
  if (
      not seg_norm
      or seg_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
      or seg_norm in _SAFE_CONTAINER_METADATA_KEYS
      or seg_norm.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
  ):
    return False
  if is_sensitive_key(seg_bare, is_container=False):
    return True
  n = len(text)
  val_start, _ = _skip_kv_whitespace(text, seg_end)
  is_quoted_or_container_val = val_start < n and (
      text[val_start] in ('"', "'", "{", "[", "(")
      or _starts_with_odd_escaped_quote(text, val_start)
  )
  if (
      seg_conn == "="
      and seg_end < n
      and text[seg_end].isspace()
      and not is_quoted_or_container_val
  ):
    return False
  if _is_namespace_colon_segment(seg_bare, allow_upper=seg_bare.isupper()):
    return True
  if seg_conn[0].isspace():
    return True
  if seg_end < n and not text[seg_end].isspace():
    return True
  return is_quoted_or_container_val


def _has_same_line_value_after(text: str, pos: int) -> bool:
  """Returns True when same-line value text follows a quote at ``pos``."""
  n = len(text)
  p = pos
  while p < n and text[p] in (" ", "\t"):
    p += 1
  if p >= n:
    return False
  ch = text[p]
  if ch.isspace() or ch in ",;)}]":
    return False
  if ch == "\\":
    bs = 0
    while p + bs < n and text[p + bs] == "\\":
      bs += 1
    if bs % 2 == 1 and p + bs < n and text[p + bs] in ("t", "r", "n"):
      return False
  return True


def _is_valid_dns_host_syntax(host: str) -> bool:
  """Returns True when ``host`` has valid DNS hostname or IPv4 syntax."""
  if not host or len(host) > 253 or not host.isascii():
    return False
  parts = host.split(".")
  if not all(
      1 <= len(part) <= 63
      and not part.startswith("-")
      and not part.endswith("-")
      and all(c.isalnum() or c == "-" for c in part)
      for part in parts
  ):
    return False
  if len(parts) > 1 and parts[-1].isdigit():
    return len(parts) == 4 and all(
        len(part) <= 3 and part.isdigit() and int(part) <= 255 for part in parts
    )
  return True


def _is_likely_url_hostname(host: str) -> bool:
  """Returns True when ``host`` looks like a real hostname or IPv4 address."""
  if not _is_valid_dns_host_syntax(host):
    return False
  lower = host.lower()
  if lower == "localhost":
    return True
  if "." not in lower:
    return False
  parts = lower.split(".")
  if len(parts) == 4 and all(
      len(part) <= 3 and part.isdigit() and int(part) <= 255 for part in parts
  ):
    return True
  tld = parts[-1]
  return (
      tld in _COMMON_URL_HOST_TLDS
      or (len(tld) == 2 and tld.isascii() and tld.isalpha())
      or (
          len(parts) >= 3
          and 2 <= len(tld) <= 24
          and tld.isascii()
          and tld.isalpha()
      )
  )


@functools.lru_cache(maxsize=2048)
def _is_namespace_colon_segment_cached(seg: str, allow_upper: bool) -> bool:
  cleaned = seg.replace("_", "").replace("-", "")
  if not cleaned or not cleaned.isalnum():
    return False
  if seg[0].islower() and seg.islower():
    return True
  if allow_upper and seg[0].isupper() and seg.isupper():
    return True
  return False


def _is_namespace_colon_segment(seg: str, *, allow_upper: bool = False) -> bool:
  """Returns True for short namespace words (``[a-z][a-z0-9_-]*``, or upper)."""
  if not isinstance(seg, str) or not seg or len(seg) > 24:
    return False
  return _is_namespace_colon_segment_cached(seg, allow_upper)


@functools.lru_cache(maxsize=2048)
def _is_namespace_colon_path_cached(seg: str, allow_upper: bool) -> bool:
  if "/" in seg or "." in seg:
    parts = seg.replace(".", "/").split("/")
    if len(parts) > 6:
      return False
    return all(
        part
        and not is_sensitive_key(part, is_container=False)
        and _is_namespace_colon_segment(
            part, allow_upper=allow_upper or part.isupper()
        )
        for part in parts
    )
  return not is_sensitive_key(
      seg, is_container=False
  ) and _is_namespace_colon_segment(
      seg, allow_upper=allow_upper or seg.isupper()
  )


def _is_namespace_colon_path(seg: str, *, allow_upper: bool = True) -> bool:
  """Returns True for a non-sensitive namespace segment or slash/dot path."""
  if not isinstance(seg, str) or not seg or len(seg) > 64:
    return False
  return _is_namespace_colon_path_cached(seg, allow_upper)


_SAFE_VERSION_NS_PREFIXES = frozenset(
    {
        "api",
        "tenant",
        "service",
        "app",
        "cluster",
        "namespace",
        "ns",
        "svc",
        "project",
        "org",
        "sdk",
        "server",
        "client",
        "host",
        "node",
        "pod",
        "web",
        "grpc",
        "http",
        "rest",
    }
)


def _is_safe_version_or_numeric_ns_path(seg: str) -> bool:
  """Returns True for safe IPv4 or version/numeric-tail namespace paths."""
  if not seg or len(seg) > 64 or ("/" not in seg and "." not in seg):
    return False
  parts = seg.replace(".", "/").split("/")
  if not (2 <= len(parts) <= 6) or any(not p for p in parts):
    return False
  if any(is_sensitive_key(p, is_container=False) for p in parts):
    return False
  if (
      "/" not in seg
      and len(parts) == 4
      and all(
          p.isascii()
          and p.isdigit()
          and (len(p) == 1 or not p.startswith("0"))
          and 0 <= int(p) <= 255
          for p in parts
      )
  ):
    return True
  if (
      not parts[-1].isascii()
      or not parts[-1].isdigit()
      or len(parts[-1]) > 4
      or parts[0].isdigit()
  ):
    return False
  for p in parts[:-1]:
    if _NON_CONTAINER_VERSION_SEG_RE.fullmatch(p):
      continue
    if p.isascii() and p.isdigit() and len(p) <= 4:
      continue
    if p.lower() in _SAFE_VERSION_NS_PREFIXES:
      continue
    p_norm = _normalize_key_name(p)
    if p_norm in (
        "prod",
        "production",
        "staging",
        "stage",
        "dev",
        "development",
        "qa",
        "uat",
        "sandbox",
        "local",
    ):
      continue
    if (
        p_norm in _SAFE_CONTAINER_METADATA_KEYS
        and not is_sensitive_key(p, is_container=False)
        and p_norm not in _SAFE_DIAGNOSTIC_SCALAR_KEYS
    ):
      continue
    return False
  return True


@functools.lru_cache(maxsize=2048)
def _classify_colon_namespace_seg_cached(
    seg_bare: str, norm_seg: str
) -> tuple[bool, bool]:
  """Cached implementation of _classify_colon_namespace_seg."""
  is_version_ns = bool(_NON_CONTAINER_VERSION_SEG_RE.fullmatch(seg_bare))
  is_env_ns = norm_seg in (
      "prod",
      "production",
      "staging",
      "stage",
      "dev",
      "development",
      "qa",
      "uat",
      "sandbox",
      "local",
  )
  is_upper_tag_ns = (
      seg_bare.isupper() and seg_bare.isalpha() and 2 <= len(seg_bare) <= 12
  )
  seg_is_diag_exact = norm_seg in _SAFE_DIAGNOSTIC_SCALAR_KEYS
  is_safe_meta_ns = (
      norm_seg in _SAFE_CONTAINER_METADATA_KEYS
      and not is_sensitive_key(seg_bare, is_container=False)
      and not seg_is_diag_exact
  )
  is_known_tight_ns = (
      is_version_ns or is_env_ns or is_upper_tag_ns or is_safe_meta_ns
  )
  if not is_known_tight_ns and ("/" in seg_bare or "." in seg_bare):
    sep = "/" if "/" in seg_bare else "."
    parts = seg_bare.split(sep)
    if 2 <= len(parts) <= 6 and all(
        part
        and not is_sensitive_key(part, is_container=False)
        and _classify_colon_namespace_seg(part, _normalize_key_name(part))[0]
        for part in parts
    ):
      is_known_tight_ns = True
  if not is_known_tight_ns and _is_safe_version_or_numeric_ns_path(seg_bare):
    is_known_tight_ns = True
  is_title_ns = (
      2 <= len(seg_bare) <= 24
      and seg_bare[0].isupper()
      and seg_bare[1:].islower()
      and seg_bare.isalpha()
  )
  return is_known_tight_ns, is_title_ns


def _classify_colon_namespace_seg(
    seg_bare: str, norm_seg: str
) -> tuple[bool, bool]:
  """Returns ``(is_known_tight_ns, is_title_ns)`` for a colon namespace seg."""
  if len(seg_bare) <= 128:
    return _classify_colon_namespace_seg_cached(seg_bare, norm_seg)
  return _classify_colon_namespace_seg_cached.__wrapped__(seg_bare, norm_seg)


@functools.lru_cache(maxsize=2048)
def _has_auth_status_container_tok_cached(container_name: str) -> bool:
  norm = _normalize_key_name(container_name)
  return any(tok in norm for tok in _AUTH_STATUS_CONTAINER_TOKS)


def _has_auth_status_container_tok(container_name: str) -> bool:
  """Returns True if container_name contains an auth status container token."""
  if len(container_name) <= 128:
    return _has_auth_status_container_tok_cached(container_name)
  return _has_auth_status_container_tok_cached.__wrapped__(container_name)


def _is_tight_colon_ident(seg: str) -> bool:
  """Returns True for a tight colon-chain identifier segment."""
  return _is_valid_tight_ident_path(seg, require_alpha=False)


def _has_tight_eq_leaf_ahead(
    text: str,
    pos: int,
    prev_seg: str,
    *,
    max_hops: int = 12,
    allow_eq_nl_check: bool = True,
) -> bool:
  """Returns True when tight colon-chained segments end in an ``=`` leaf."""
  n = len(text)
  cur = pos
  prev_norm = _normalize_key_name(prev_seg)
  for _ in range(max_hops):
    if cur >= n or text[cur] not in _PATH_SEG_START_CHARS:
      return False
    seg_m = _BARE_KV_RE.match(text, cur, min(n, cur + 256))
    if seg_m is None or seg_m.start("bare") != cur:
      return False
    seg_bare = seg_m.group("bare") or ""
    if not _is_tight_colon_ident(seg_bare):
      return False
    seg_conn = seg_m.group("conn")
    seg_end = seg_m.end()
    if seg_conn.strip() == "=" and _has_eq_value(
        text, seg_end, allow_nl_header_check=allow_eq_nl_check
    ):
      seg_norm = _normalize_key_name(seg_bare)
      if (
          seg_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
          or seg_norm in _ALL_SAFE_COUNT_KEYS
          or seg_norm in ("status", "reason", "result", "state")
      ):
        return False
      return is_sensitive_key(
          seg_bare, is_container=False
      ) or _is_explicit_container_eq_leaf(
          seg_bare,
          seg_conn,
          text,
          seg_end,
          prev_norm,
          allow_nl_header_check=allow_eq_nl_check,
      )
    if seg_conn == ":":
      cur = seg_end
      prev_norm = _normalize_key_name(seg_bare)
      continue
    return False
  return False


def _is_valid_unquoted_colon_val(
    text: str, seg_end: int, val_s: int, val_nl: int
) -> bool:
  """Returns True when an unquoted same-line colon value may be redacted."""
  if (
      val_nl != 0
      or val_s <= seg_end
      or val_s >= len(text)
      or _CRITICAL_ERROR_MARKERS_RE.match(text, val_s) is not None
  ):
    return False
  raw_val_tok = text[val_s : _scan_bare_value_end(text, val_s)].strip()
  return (
      bool(raw_val_tok)
      and not raw_val_tok.endswith(":")
      and raw_val_tok.lower() not in _PROSE_PREDICATE_WORDS
  )


def _has_tight_colon_sens_leaf_ahead(
    text: str,
    pos: int,
    *,
    max_hops: int = 8,
    allow_unquoted: bool = False,
    unquoted_unknown_budget: int = 8,
) -> bool:
  """Returns True when tight colon segments end in a quoted/container leaf."""
  n = len(text)
  cur = pos
  unknown_seen = 0
  prev_unknown = False
  for _ in range(max_hops):
    if prev_unknown:
      unknown_seen += 1
      if unknown_seen > unquoted_unknown_budget:
        allow_unquoted = False
      prev_unknown = False
    if cur >= n or text[cur] not in _PATH_SEG_START_CHARS:
      return False
    seg_m = _BARE_KV_RE.match(text, cur, min(n, cur + 256))
    if seg_m is None or seg_m.start("bare") != cur:
      return False
    seg_bare = seg_m.group("bare") or ""
    if not _is_tight_colon_ident(seg_bare):
      return False
    seg_conn = seg_m.group("conn")
    if seg_conn != ":":
      return False
    seg_end = seg_m.end()
    seg_norm = _normalize_key_name(seg_bare)
    is_known_ns, is_title_ns = _classify_colon_namespace_seg(seg_bare, seg_norm)
    is_sens_seg = (
        is_sensitive_key(seg_bare, is_container=False)
        and seg_norm not in _SAFE_DIAGNOSTIC_SCALAR_KEYS
        and seg_norm not in _ALL_SAFE_COUNT_KEYS
    )
    is_sens_cont = is_sensitive_key(seg_bare, is_container=True)
    prev_unknown = not (is_known_ns or is_sens_seg or is_sens_cont)
    if is_sens_seg:
      if _has_colon_value_sep(text, seg_end):
        val_s, val_nl = _skip_kv_whitespace(text, seg_end)
        if (
            val_nl == 0
            and val_s < n
            and (
                text[val_s] in ('"', "'", "{", "[", "(")
                or _PY_STR_PREFIX_RE.match(text, val_s) is not None
                or _starts_with_odd_escaped_quote(text, val_s)
                or (
                    allow_unquoted
                    and _is_valid_unquoted_colon_val(
                        text, seg_end, val_s, val_nl
                    )
                )
            )
        ):
          return True
        return False
      cur = seg_end
      continue
    if (
        is_known_ns
        or is_title_ns
        or is_sens_cont
        or _is_namespace_colon_path(seg_bare, allow_upper=False)
        or (seg_bare.islower() and any(c.isalpha() for c in seg_bare))
    ):
      cur = seg_end
      continue
    return False
  return False


def _scan_url_authority_and_safe_path(
    text: str, scheme_colon_end: int
) -> tuple[int, tuple[int, int] | None, bool]:
  """Scans URL authority and safe non-KV path segments.

  Redacts embedded ``user:pass@`` userinfo passwords. Returns
  ``(new_url_pos, auth_redact_span, stopped_at_kv_seg)`` where
  ``auth_redact_span`` is ``(pass_start, pass_end)`` when embedded userinfo
  password is present, and ``stopped_at_kv_seg`` is True when ``new_url_pos``
  points directly at the start of a URL path segment containing a sensitive
  KV assignment or colon segment.
  """
  n = len(text)
  if text.startswith("//", scheme_colon_end):
    p = scheme_colon_end + 2
  elif text.startswith("\\/\\/", scheme_colon_end):
    p = scheme_colon_end + 4
  else:
    return scheme_colon_end, None, False

  auth_start = p
  hard_p = auth_start
  colon_pos = -1
  last_colon_pos = -1
  first_at_pos = -1
  last_at_pos = -1
  at_count = 0
  first_host_break_pos = -1
  first_host_break_ch = ""
  first_host_break_was_valid_port = False
  first_host_break_key = ""
  last_kv_key_before_at = ""
  cur_cand_break_pos = -1
  cur_cand_break_ch = ""
  cur_cand_had_valid_port = False
  cur_cand_had_valid_host = False
  cur_cand_had_valid_host_syntax = False
  cur_cand_first_key = ""
  cur_cand_last_key = ""
  confirmed_post_at_break_pos = -1
  single_label_amp_break_pos = -1
  pending_bare_break_pos = -1
  first_passwordless_break_pos = -1
  while (
      hard_p < n
      and not text[hard_p].isspace()
      and text[hard_p] not in _URL_AUTH_HARD_STOP_CHARS
  ):
    ch = text[hard_p]
    if ch == "\\":
      bs = 0
      while hard_p + bs < n and text[hard_p + bs] == "\\":
        bs += 1
      if (
          hard_p + bs < n
          and text[hard_p + bs] in ("/", "t", "r", "n", '"', "'")
          and bs % 2 == 1
      ):
        hard_p += bs - 1
        break
      hard_p += bs
      continue
    if colon_pos == -1 and last_at_pos == -1:
      if ch in _URL_STOP_CHARS or ch == "=":
        break
      if ch == ":":
        colon_pos = hard_p
        last_colon_pos = hard_p
      elif ch == "@":
        first_at_pos = hard_p
        last_at_pos = hard_p
        at_count = 1
    else:
      if ch in ("&", ",", ";"):
        if last_at_pos == -1:
          kv_m = _URL_DELIM_KV_RE.match(text, hard_p)
          if kv_m is not None:
            kv_name = text[hard_p + 1 : kv_m.end() - 1]
            kv_name_norm = _normalize_key_name(kv_name)
            last_kv_key_before_at = kv_name_norm
            if first_host_break_pos == -1:
              kv_port_len = hard_p - last_colon_pos - 1
              is_valid_port = (
                  0 < kv_port_len <= 5
                  and text[last_colon_pos + 1 : hard_p].isascii()
                  and text[last_colon_pos + 1 : hard_p].isdigit()
                  and int(text[last_colon_pos + 1 : hard_p]) <= 65535
              )
              if is_valid_port and last_colon_pos == colon_pos:
                first_host_break_pos = hard_p
                first_host_break_ch = ch
                first_host_break_was_valid_port = True
                first_host_break_key = kv_name_norm
              elif (
                  is_sensitive_key(kv_name, is_container=False)
                  or kv_name_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
              ):
                first_host_break_pos = hard_p
                first_host_break_ch = ch
                first_host_break_key = kv_name_norm
        else:
          kv_m = _URL_DELIM_KV_RE.match(text, hard_p)
          if kv_m is not None:
            kv_name = text[hard_p + 1 : kv_m.end() - 1]
            kv_name_norm = _normalize_key_name(kv_name)
            cur_cand_last_key = kv_name_norm
            if cur_cand_break_pos == -1:
              kv_port_len = (
                  hard_p - last_colon_pos - 1
                  if last_colon_pos > last_at_pos
                  else 0
              )
              is_valid_port = (
                  0 < kv_port_len <= 5
                  and text[last_colon_pos + 1 : hard_p].isascii()
                  and text[last_colon_pos + 1 : hard_p].isdigit()
                  and int(text[last_colon_pos + 1 : hard_p]) <= 65535
              )
              has_port = is_valid_port and last_colon_pos > last_at_pos
              host_end = last_colon_pos if has_port else hard_p
              host_slice = text[last_at_pos + 1 : host_end]
              cur_cand_break_pos = hard_p
              cur_cand_break_ch = ch
              cur_cand_had_valid_port = has_port
              cur_cand_had_valid_host_syntax = len(
                  host_slice
              ) <= 253 and _is_valid_dns_host_syntax(host_slice)
              cur_cand_had_valid_host = len(
                  host_slice
              ) <= 253 and _is_likely_url_hostname(host_slice)
              cur_cand_first_key = kv_name_norm
              if (
                  first_passwordless_break_pos == -1
                  and colon_pos == -1
                  and at_count == 1
                  and cur_cand_had_valid_host_syntax
              ):
                first_passwordless_break_pos = hard_p
      if ch in ("&", ",", ";", ")", "'"):
        if last_at_pos == -1 and first_host_break_pos == -1:
          port_len = (
              hard_p - last_colon_pos - 1
              if (last_colon_pos != -1 and last_colon_pos > last_at_pos)
              else 0
          )
          if 0 < port_len <= 5:
            port_s = text[last_colon_pos + 1 : hard_p]
            if port_s.isascii() and port_s.isdigit() and int(port_s) <= 65535:
              host_slice = text[auth_start:last_colon_pos]
              if (
                  len(host_slice) <= 253
                  and _is_valid_dns_host_syntax(host_slice)
                  and last_colon_pos == colon_pos
              ):
                first_host_break_pos = hard_p
                first_host_break_ch = ch
                first_host_break_was_valid_port = True
        elif last_at_pos != -1 and cur_cand_break_pos == -1:
          port_len = (
              hard_p - last_colon_pos - 1 if last_colon_pos > last_at_pos else 0
          )
          has_valid_port = False
          host_slice = ""
          if 0 < port_len <= 5:
            port_s = text[last_colon_pos + 1 : hard_p]
            if port_s.isascii() and port_s.isdigit() and int(port_s) <= 65535:
              cand_host = text[last_at_pos + 1 : last_colon_pos]
              if len(cand_host) <= 253 and _is_valid_dns_host_syntax(cand_host):
                has_valid_port = True
                host_slice = cand_host
          if has_valid_port:
            cur_cand_break_pos = hard_p
            cur_cand_break_ch = ch
            cur_cand_had_valid_port = True
            cur_cand_had_valid_host_syntax = True
            cur_cand_had_valid_host = _is_likely_url_hostname(host_slice)
            cur_cand_first_key = ""
          else:
            host_slice = text[last_at_pos + 1 : hard_p]
            if len(host_slice) <= 253 and _is_likely_url_hostname(host_slice):
              cur_cand_break_pos = hard_p
              cur_cand_break_ch = ch
              cur_cand_had_valid_port = False
              cur_cand_had_valid_host_syntax = True
              cur_cand_had_valid_host = True
              cur_cand_first_key = ""
          if (
              cur_cand_break_pos != -1
              and first_passwordless_break_pos == -1
              and colon_pos == -1
              and at_count == 1
              and cur_cand_had_valid_host_syntax
          ):
            first_passwordless_break_pos = hard_p
      if ch == ":":
        last_colon_pos = hard_p
        if (
            colon_pos == -1
            and first_at_pos != -1
            and first_host_break_pos == -1
            and cur_cand_break_pos == -1
            and confirmed_post_at_break_pos == -1
            and first_passwordless_break_pos == -1
        ):
          colon_pos = hard_p
      elif ch == "@":
        if cur_cand_break_pos != -1 and confirmed_post_at_break_pos == -1:
          cand_last_is_sens_or_email = bool(cur_cand_last_key) and (
              is_sensitive_key(cur_cand_last_key, is_container=False)
              or cur_cand_last_key in _URL_EMAIL_OR_REDIRECT_PARAM_KEYS
          )
          if (
              cur_cand_had_valid_host
              or (cur_cand_had_valid_port and cur_cand_had_valid_host_syntax)
              or (
                  cur_cand_break_ch in (",", ";")
                  and cur_cand_had_valid_host_syntax
              )
          ) and cand_last_is_sens_or_email:
            confirmed_post_at_break_pos = cur_cand_break_pos
          elif (
              single_label_amp_break_pos == -1
              and cur_cand_break_ch == "&"
              and cur_cand_had_valid_host_syntax
              and not cur_cand_had_valid_host
              and cand_last_is_sens_or_email
          ):
            single_label_amp_break_pos = cur_cand_break_pos
          elif (
              pending_bare_break_pos == -1
              and cur_cand_break_ch != "&"
              and cur_cand_had_valid_host
              and not cur_cand_first_key
              and not cur_cand_last_key
          ):
            pending_bare_break_pos = cur_cand_break_pos
        at_count += 1
        last_at_pos = hard_p
        cur_cand_break_pos = -1
        cur_cand_break_ch = ""
        cur_cand_had_valid_port = False
        cur_cand_had_valid_host = False
        cur_cand_had_valid_host_syntax = False
        cur_cand_first_key = ""
        cur_cand_last_key = ""
    hard_p += 1

  if last_at_pos == -1:
    if first_host_break_pos != -1:
      hard_p = first_host_break_pos
  else:
    final_end = cur_cand_break_pos if cur_cand_break_pos != -1 else hard_p
    post_at_port_len = (
        final_end - last_colon_pos - 1
        if (last_colon_pos > last_at_pos and last_colon_pos < final_end)
        else 0
    )
    has_port_after_at = (
        0 < post_at_port_len <= 5
        and text[last_colon_pos + 1 : final_end].isascii()
        and text[last_colon_pos + 1 : final_end].isdigit()
        and int(text[last_colon_pos + 1 : final_end]) <= 65535
    )
    post_at_host_end = last_colon_pos if has_port_after_at else final_end
    post_at_is_valid_host = post_at_host_end - (
        last_at_pos + 1
    ) <= 253 and _is_likely_url_hostname(
        text[last_at_pos + 1 : post_at_host_end]
    )
    has_path_after_at = (
        cur_cand_break_pos == -1
        and hard_p < n
        and (text[hard_p] in ("/", "?") or text.startswith("\\/", hard_p))
    )
    should_rewind_pre_at = False
    if (
        first_host_break_pos != -1
        and first_host_break_pos < last_at_pos
        and first_host_break_was_valid_port
    ):
      prefix = text[auth_start:colon_pos]
      prefix_is_host_syntax = len(prefix) <= 253 and _is_valid_dns_host_syntax(
          prefix
      )
      prefix_is_host = len(prefix) <= 253 and _is_likely_url_hostname(prefix)
      last_key_is_sensitive = bool(last_kv_key_before_at) and is_sensitive_key(
          last_kv_key_before_at, is_container=False
      )
      last_key_is_email_or_redirect = (
          last_kv_key_before_at in _URL_EMAIL_OR_REDIRECT_PARAM_KEYS
      )
      pre_is_bare_break = (
          first_host_break_ch != "&"
          and not first_host_break_key
          and not last_kv_key_before_at
      )
      should_rewind_pre_at = prefix_is_host_syntax and (
          (
              not post_at_is_valid_host
              and (last_key_is_sensitive or last_key_is_email_or_redirect)
          )
          or (
              prefix_is_host
              and (
                  last_key_is_sensitive
                  or last_key_is_email_or_redirect
                  or (pre_is_bare_break and not has_path_after_at)
              )
          )
      )
    if should_rewind_pre_at:
      hard_p = first_host_break_pos
    elif first_passwordless_break_pos != -1:
      hard_p = first_passwordless_break_pos
    elif confirmed_post_at_break_pos != -1:
      hard_p = confirmed_post_at_break_pos
    elif single_label_amp_break_pos != -1 and (
        not post_at_is_valid_host
        or cur_cand_break_pos != -1
        or not has_path_after_at
    ):
      hard_p = single_label_amp_break_pos
    elif (
        cur_cand_break_pos != -1
        and cur_cand_had_valid_host_syntax
        and not post_at_is_valid_host
        and bool(cur_cand_last_key)
        and (
            is_sensitive_key(cur_cand_last_key, is_container=False)
            or cur_cand_last_key in _URL_EMAIL_OR_REDIRECT_PARAM_KEYS
        )
    ):
      hard_p = cur_cand_break_pos
    elif (
        pending_bare_break_pos != -1
        and not has_path_after_at
        and post_at_is_valid_host
    ):
      hard_p = pending_bare_break_pos
    elif cur_cand_break_pos != -1:
      hard_p = cur_cand_break_pos

  auth_redact_span: tuple[int, int] | None = None
  at_pos = text.rfind("@", auth_start, hard_p)
  if at_pos != -1:
    username_end = (
        colon_pos if (colon_pos != -1 and colon_pos < at_pos) else at_pos
    )
    if any(
        c in _URL_STOP_CHARS or c == "=" for c in text[auth_start:username_end]
    ):
      at_pos = -1
  if at_pos != -1:
    if colon_pos != -1 and colon_pos + 1 < at_pos:
      auth_redact_span = (colon_pos + 1, at_pos)
    p = at_pos + 1
  else:
    p = auth_start

  while p < n and not text[p].isspace() and text[p] not in _URL_STOP_CHARS:
    if text[p] == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if (
          p + bs < n
          and text[p + bs] in ("/", "t", "r", "n", '"', "'")
          and bs % 2 == 1
      ):
        p += bs - 1
        break
      p += bs
    else:
      p += 1
  auth_end = p

  url_pos = auth_end
  while url_pos < n:
    if text[url_pos] == "/":
      sep_len = 1
    elif text.startswith("\\/", url_pos):
      sep_len = 2
    else:
      break
    seg_start = url_pos + sep_len
    q = seg_start
    has_eq = False
    colon_pos = -1
    colon_count = 0
    while q < n and not text[q].isspace() and text[q] not in _URL_STOP_CHARS:
      ch = text[q]
      if ch == "=":
        has_eq = True
        q += 1
      elif ch == ":":
        colon_count += 1
        if colon_pos == -1:
          colon_pos = q
        q += 1
      elif ch == "\\":
        bs = 0
        while q + bs < n and text[q + bs] == "\\":
          bs += 1
        if (
            q + bs < n
            and text[q + bs] in ("/", "t", "r", "n", '"', "'")
            and bs % 2 == 1
        ):
          q += bs - 1
          break
        q += bs
      else:
        q += 1
    seg_end = q
    if has_eq:
      key_before_eq = text[seg_start:seg_end].split("=", 1)[0].lstrip("./-")
      if is_sensitive_key(key_before_eq, is_container=False) or colon_count > 0:
        return seg_start, auth_redact_span, True
      url_pos = seg_end
      continue
    if colon_count > 0:
      trailing_colon = (
          colon_count == 1
          and colon_pos == seg_end - 1
          and not (
              seg_end < n
              and (text[seg_end] == "/" or text.startswith("\\/", seg_end))
          )
      )
      if not trailing_colon:
        return seg_start, auth_redact_span, True
      key_seg = text[seg_start : seg_end - 1]
      val_start, _ = _skip_kv_whitespace(text, seg_end)
      is_container = val_start < n and text[val_start] in ("{", "[", "(")
      if is_sensitive_key(key_seg, is_container=is_container):
        return seg_start, auth_redact_span, True
      url_pos = seg_end
      break
    url_pos = seg_end
  return url_pos, auth_redact_span, False


def _resolve_container_next_line_child(
    text: str,
    bare_start: int,
    next_val_start: int,
    prev_seg: str,
    active_container: str,
    *,
    max_nl_hops: int = 1,
    head_has_path_sep: bool = False,
    seen_containers: frozenset[str] | None = None,
    nl_depth: int = 0,
    out_sensitive_hit: list[bool] | None = None,
) -> tuple[str | None, str, int, int, int] | None:
  """Resolves a single next-line child KV under a container header."""
  n = len(text)
  if next_val_start >= n or text[next_val_start] not in _PATH_SEG_START_CHARS:
    return None
  next_m = _BARE_KV_RE.match(text, next_val_start, min(n, next_val_start + 256))
  skip_sensitive_check = (
      next_m is not None
      and next_m.start("bare") == next_val_start
      and next_m.group("conn").strip() == ":"
      and (next_m.end() >= n or text[next_m.end()] not in _PATH_SEG_START_CHARS)
      and not is_sensitive_key(next_m.group("bare") or "", is_container=False)
  )
  if not skip_sensitive_check:
    is_sens = _is_sensitive_header_at(
        text,
        next_val_start,
        allow_mismatched_quote=True,
    )
    if out_sensitive_hit is not None:
      out_sensitive_hit.append(is_sens)
    if is_sens:
      return None
  if next_m is None or next_m.start("bare") != next_val_start:
    return None
  seg_bare = next_m.group("bare") or ""
  seg_conn = next_m.group("conn")
  seg_conn_stripped = seg_conn.strip()
  seg_end = next_m.end()
  if seg_conn_stripped not in (":", "="):
    return None
  seg_norm = _normalize_key_name(seg_bare)
  prev_norm = _normalize_key_name(prev_seg)
  seg_is_metadata = seg_norm in _SAFE_CONTAINER_METADATA_KEYS
  seg_is_diag_exact = seg_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
  seg_is_diag_suffix = seg_norm.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
  seg_is_diag = seg_is_diag_exact or seg_is_diag_suffix
  seg_allows_eq_safe_tail = (
      seg_is_diag_exact
      or seg_is_metadata
      or (seg_is_diag_suffix and head_has_path_sep)
  )
  if (
      (
          seg_allows_eq_safe_tail
          and seg_conn_stripped == "="
          and _has_eq_value(text, seg_end)
      )
      or (
          seg_is_diag
          and seg_conn_stripped == ":"
          and _has_colon_value_sep(text, seg_end)
      )
  ) and not is_sensitive_key(
      seg_bare if seg_is_metadata else f"{active_container}:{seg_bare}",
      is_container=False,
  ):
    return None, seg_conn, seg_end, 0, seg_end
  if seg_conn_stripped == ":" and (
      bool(_extract_container_colon_head(seg_bare))
      or _is_namespace_colon_path(seg_bare, allow_upper=True)
  ):
    return _resolve_container_continuation(
        text,
        bare_start,
        next_val_start,
        prev_seg,
        active_container,
        max_nl_hops=max_nl_hops,
        head_has_path_sep=True,
        seen_containers=seen_containers,
        nl_depth=nl_depth,
    )
  if _is_explicit_container_eq_leaf(
      seg_bare,
      seg_conn,
      text,
      seg_end,
      prev_norm,
  ) or (
      seg_norm != prev_norm
      and (seg_conn_stripped != "=" or _has_eq_value(text, seg_end))
      and (seg_conn_stripped != ":" or _has_colon_value_sep(text, seg_end))
      and _is_canonical_colon_key_segment(
          prev_seg,
          seg_bare,
          allow_suffix=True,
          container_seg=active_container,
      )
  ):
    if (
        seg_end < n
        and not text[seg_end].isspace()
        and text[seg_end] not in "{[(\\"
    ):
      leaf_val_start, leaf_nl_count = seg_end, 0
    else:
      leaf_val_start, leaf_nl_count = _skip_kv_whitespace(text, seg_end)
    return (
        text[bare_start : next_m.end("bare")],
        seg_conn,
        leaf_val_start,
        leaf_nl_count,
        seg_end,
    )
  return None


def _is_next_line_raw_or_b64_eq(text: str, pos: int) -> bool:
  """Returns True for raw text or an unquoted ``=``-padded token at ``pos``."""
  n = len(text)
  bare_m = _BARE_KV_RE.match(text, pos, min(n, pos + 256))
  if bare_m is None:
    return True
  conn = bare_m.group("conn")
  if conn.strip() != "=":
    return False
  end = bare_m.end()
  if not _has_eq_value(text, end):
    return True
  if conn == "=" and end < n and text[end].isspace():
    val_s, _ = _skip_kv_whitespace(text, end)
    if val_s < n and text[val_s] not in ('"', "'", "{", "[", "("):
      return True
  return False


def _is_cookie_header_key_norm(norm_key: str) -> bool:
  """Returns True if a normalized key name denotes a cookie header."""
  return norm_key in (
      "cookie",
      "cookies",
      "set_cookie",
      "set_cookies",
  ) or norm_key.endswith(("_cookie", "_cookies"))


class _ColonSegFacts(NamedTuple):
  """Static classification facts for a colon-chain segment."""

  seg_norm: str
  seg_is_metadata: bool
  seg_is_diag_exact: bool
  seg_is_diag_suffix: bool
  nested_cont: str
  nested_cont_norm: str
  seg_is_sens: bool
  is_known_tight_ns: bool
  is_title_ns: bool
  is_ns_path: bool
  is_tight_ident: bool
  nested_has_auth_tok: bool
  seg_tail: str
  seg_tail_norm: str
  canon_leaf_static: bool | None


class _BareHeadFacts(NamedTuple):
  """Static classification facts for a bare KV head."""

  norm_head: str
  is_cookie_head: bool
  head_cont: str
  head_has_unknown_ns: bool
  is_sens_false: bool
  is_sens_true: bool
  lower_bare: str
  is_multiword_tail: bool
  has_sep: bool
  tail: str


@functools.lru_cache(maxsize=2048)
def _get_colon_seg_facts_cached(seg_bare: str) -> _ColonSegFacts:
  seg_norm = _normalize_key_name(seg_bare)
  seg_is_metadata = seg_norm in _SAFE_CONTAINER_METADATA_KEYS
  seg_is_diag_exact = seg_norm in _SAFE_DIAGNOSTIC_SCALAR_KEYS
  seg_is_diag_suffix = seg_norm.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
  nested_cont = _extract_container_colon_head(seg_bare)
  nested_cont_norm = _normalize_key_name(nested_cont) if nested_cont else ""
  seg_is_sens = is_sensitive_key(seg_bare, is_container=False)
  is_known_tight_ns, is_title_ns = _classify_colon_namespace_seg(
      seg_bare, seg_norm
  )
  is_ns_path = _is_namespace_colon_path(seg_bare, allow_upper=True)
  is_tight_ident = _is_tight_colon_ident(seg_bare)
  nested_has_auth_tok = (
      _has_auth_status_container_tok(nested_cont_norm)
      if nested_cont_norm
      else False
  )
  seg_tail = seg_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
  seg_tail_norm = _normalize_key_name(seg_tail)
  canon_leaf_static = (
      None
      if (
          "/" in seg_bare
          or "." in seg_bare
          or seg_norm in _COMPOUND_SENSITIVE_KEY_TAILS
      )
      else _is_canonical_colon_key_segment_impl(
          "", seg_bare, allow_suffix=True, container_seg=""
      )
  )
  return _ColonSegFacts(
      seg_norm=seg_norm,
      seg_is_metadata=seg_is_metadata,
      seg_is_diag_exact=seg_is_diag_exact,
      seg_is_diag_suffix=seg_is_diag_suffix,
      nested_cont=nested_cont,
      nested_cont_norm=nested_cont_norm,
      seg_is_sens=seg_is_sens,
      is_known_tight_ns=is_known_tight_ns,
      is_title_ns=is_title_ns,
      is_ns_path=is_ns_path,
      is_tight_ident=is_tight_ident,
      nested_has_auth_tok=nested_has_auth_tok,
      seg_tail=seg_tail,
      seg_tail_norm=seg_tail_norm,
      canon_leaf_static=canon_leaf_static,
  )


def _get_colon_seg_facts(seg_bare: str) -> _ColonSegFacts:
  """Returns cached static classification facts for a colon-chain segment."""
  if len(seg_bare) <= 128:
    return _get_colon_seg_facts_cached(seg_bare)
  return _get_colon_seg_facts_cached.__wrapped__(seg_bare)


@functools.lru_cache(maxsize=2048)
def _get_bare_head_facts_cached(head_bare: str) -> _BareHeadFacts:
  norm_head = _normalize_key_name(head_bare)
  is_cookie_head = _is_cookie_header_key_norm(norm_head)
  head_cont = "" if is_cookie_head else _extract_container_colon_head(head_bare)
  head_has_unknown_ns = _has_unknown_path_segment(head_bare)
  is_sens_false = is_sensitive_key(head_bare, is_container=False)
  is_sens_true = is_sensitive_key(head_bare, is_container=True)
  lower_bare = head_bare.lower()
  has_sep = "/" in head_bare or "." in head_bare
  tail = (
      head_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1] if has_sep else head_bare
  )
  is_multiword_tail = lower_bare in _MULTIWORD_KEY_TAIL_WORDS
  return _BareHeadFacts(
      norm_head=norm_head,
      is_cookie_head=is_cookie_head,
      head_cont=head_cont,
      head_has_unknown_ns=head_has_unknown_ns,
      is_sens_false=is_sens_false,
      is_sens_true=is_sens_true,
      lower_bare=lower_bare,
      is_multiword_tail=is_multiword_tail,
      has_sep=has_sep,
      tail=tail,
  )


def _get_bare_head_facts(head_bare: str) -> _BareHeadFacts:
  """Returns cached static classification facts for a bare KV head."""
  if len(head_bare) <= 128:
    return _get_bare_head_facts_cached(head_bare)
  return _get_bare_head_facts_cached.__wrapped__(head_bare)


def _resolve_container_continuation(
    text: str,
    bare_start: int,
    start_pos: int,
    prev_seg: str,
    active_container: str,
    *,
    max_nl_hops: int = 3,
    head_has_path_sep: bool = False,
    head_has_unknown_ns: bool = False,
    seen_containers: frozenset[str] | None = None,
    nl_depth: int = 0,
    initial_seg_m: re.Match[str] | None = None,
    allow_eq_nl_check: bool = True,
) -> tuple[str | None, str, int, int, int] | None:
  """Resolves bounded same-line tight or spaced container continuations."""
  n = len(text)
  pos = start_pos
  cur_prev = prev_seg
  cur_container = active_container
  saw_unknown_ns = head_has_unknown_ns
  saw_colon_unknown_ns = False
  has_auth_status_ctx = not saw_unknown_ns and _has_auth_status_container_tok(
      cur_container
  )
  cont_norm = _normalize_key_name(active_container)
  prev_norm = (
      cont_norm
      if cur_prev == active_container
      else _normalize_key_name(cur_prev)
  )
  seen_containers_set = (
      set(seen_containers) if seen_containers is not None else set()
  )
  seen_containers_set.add(cont_norm)
  container_hops = 0
  last_container_m: re.Match[str] | None = None
  last_colon_m: re.Match[str] | None = None
  last_container_can_fallback = False
  hop_idx = 0
  while hop_idx < 16:
    saw_ws_before_seg = False
    while pos < n and text[pos] in (" ", "\t"):
      pos += 1
      saw_ws_before_seg = True
    seg_m: re.Match[str] | None = None
    if (
        hop_idx == 0
        and initial_seg_m is not None
        and initial_seg_m.start() == pos
    ):
      seg_m = initial_seg_m
    elif pos < n and text[pos] in _PATH_SEG_START_CHARS:
      seg_m = _BARE_KV_RE.match(text, pos, min(n, pos + 256))
    if seg_m is not None and seg_m.start("bare") == pos:
      seg_bare = seg_m.group("bare") or ""
      seg_conn = seg_m.group("conn")
      seg_conn_stripped = (
          seg_conn if seg_conn in (":", "=") else seg_conn.strip()
      )
      seg_end = seg_m.end()
      if seg_conn_stripped not in (":", "="):
        return None
      facts = _get_colon_seg_facts(seg_bare)
      (
          seg_norm,
          seg_is_metadata,
          seg_is_diag_exact,
          seg_is_diag_suffix,
          seg_nested_cont,
          nested_cont_norm,
          seg_is_sens_leaf,
          is_known_tight_ns,
          is_title_ns,
          is_ns_path,
          is_tight_ident,
          nested_has_auth_tok,
          seg_tail,
          seg_tail_norm,
          canon_leaf_static,
      ) = facts
      is_tight_no_ws_head = (
          not head_has_path_sep and hop_idx == 0 and not saw_ws_before_seg
      )
      seg_is_diag = seg_is_diag_exact or seg_is_diag_suffix
      if (
          not saw_unknown_ns
          and (
              (
                  seg_conn_stripped == "="
                  and (
                      seg_is_diag_exact
                      or seg_is_metadata
                      or (seg_is_diag_suffix and not is_tight_no_ws_head)
                  )
                  and _has_eq_value(
                      text, seg_end, allow_nl_header_check=allow_eq_nl_check
                  )
              )
              or (
                  seg_conn_stripped == ":"
                  and seg_is_diag
                  and (
                      (seg_end < n and text[seg_end] == " ")
                      or _has_colon_value_sep(text, seg_end)
                  )
              )
          )
          and not is_sensitive_key(
              seg_bare if seg_is_metadata else f"{cur_container}:{seg_bare}",
              is_container=False,
          )
      ):
        return None, seg_conn, seg_end, 0, seg_end
      if (
          not saw_unknown_ns
          and seg_conn_stripped == "="
          and "." in seg_bare
          and _has_eq_value(
              text, seg_end, allow_nl_header_check=allow_eq_nl_check
          )
      ):
        dot_parts = seg_bare.split(".")
        if (
            len(dot_parts) == 2
            and _normalize_key_name(dot_parts[0])
            in ("status", "reason", "result", "state")
            and dot_parts[1].isdigit()
        ):
          sv, snl = _skip_kv_whitespace(text, seg_end)
          if snl == 0 and sv < n:
            raw_sv = text[sv : _scan_bare_value_end(text, sv)]
            if (
                _strip_matching_quotes(raw_sv).strip().lower()
                in _SAFE_AUTH_STATUS_VALUES
            ):
              return None, seg_conn, seg_end, 0, seg_end
      nested_cont = seg_nested_cont if seg_conn_stripped == ":" else ""
      is_nested_container = bool(nested_cont)
      is_leaf_match = False
      if not is_nested_container:
        if seg_conn_stripped == "=":
          seg_is_safe_eq_leaf = not seg_is_sens_leaf and (
              seg_is_diag
              or seg_norm in _ALL_SAFE_COUNT_KEYS
              or seg_norm in ("status", "reason", "result", "state")
          )
          allow_eq_leaf = (
              not saw_unknown_ns
              or (not saw_ws_before_seg and not seg_is_safe_eq_leaf)
              or (seg_is_sens_leaf and not saw_colon_unknown_ns)
          )
          cur_cont_is_scalar_cred = _is_scalar_cred_parent(cur_container)
          if allow_eq_leaf and (
              (
                  (not cur_cont_is_scalar_cred or seg_is_sens_leaf)
                  and _is_explicit_container_eq_leaf(
                      seg_bare,
                      seg_conn,
                      text,
                      seg_end,
                      prev_norm,
                      allow_nl_header_check=allow_eq_nl_check,
                  )
              )
              or (
                  seg_norm != prev_norm
                  and _has_eq_value(
                      text, seg_end, allow_nl_header_check=allow_eq_nl_check
                  )
                  and (
                      canon_leaf_static
                      if canon_leaf_static is not None
                      else _is_canonical_colon_key_segment(
                          cur_prev,
                          seg_bare,
                          allow_suffix=True,
                          container_seg=cur_container,
                      )
                  )
              )
          ):
            is_leaf_match = True
        else:
          allow_colon_leaf = (
              not saw_colon_unknown_ns and not saw_unknown_ns
          ) or (
              not saw_ws_before_seg
              and seg_is_sens_leaf
              and not seg_is_diag
              and seg_norm not in _ALL_SAFE_COUNT_KEYS
          )
          if (
              allow_colon_leaf
              and seg_norm != prev_norm
              and (
                  (seg_end < n and text[seg_end] == " ")
                  or _has_colon_value_sep(text, seg_end)
              )
              and (
                  canon_leaf_static
                  if canon_leaf_static is not None
                  else _is_canonical_colon_key_segment(
                      cur_prev,
                      seg_bare,
                      allow_suffix=True,
                      container_seg=cur_container,
                  )
              )
          ):
            is_leaf_match = True
      if is_leaf_match:
        if (
            seg_end < n
            and not text[seg_end].isspace()
            and text[seg_end] not in "{[(\\"
        ):
          val_start, nl_count = seg_end, 0
        else:
          val_start, nl_count = _skip_kv_whitespace(text, seg_end)
        return (
            text[bare_start : seg_m.end("bare")],
            seg_conn,
            val_start,
            nl_count,
            seg_end,
        )
      tight_eq_ahead = (
          not saw_ws_before_seg
          and seg_conn == ":"
          and _has_tight_eq_leaf_ahead(
              text,
              seg_end,
              seg_bare,
              max_hops=12,
              allow_eq_nl_check=allow_eq_nl_check,
          )
      )
      tight_colon_leaf_ahead = (
          not saw_ws_before_seg
          and seg_conn == ":"
          and _has_tight_colon_sens_leaf_ahead(text, seg_end, max_hops=8)
      )
      if is_nested_container:
        if saw_colon_unknown_ns and not (
            tight_eq_ahead or tight_colon_leaf_ahead
        ):
          return None
        if (
            nl_depth > 0
            and nested_cont_norm in seen_containers_set
            and "/" not in seg_bare
            and "." not in seg_bare
        ):
          return None
        has_sep_after_cont = seg_norm != prev_norm and (
            (seg_end < n and text[seg_end] == " ")
            or _has_colon_value_sep(text, seg_end)
        )
        if container_hops < (
            12 if tight_eq_ahead else (8 if tight_colon_leaf_ahead else 3)
        ):
          last_container_can_fallback = (
              not saw_colon_unknown_ns
              and nested_cont_norm not in seen_containers_set
              and has_sep_after_cont
          )
          seen_containers_set.add(nested_cont_norm)
          container_hops += 1
          cur_container = nested_cont
          has_auth_status_ctx = not saw_unknown_ns and nested_has_auth_tok
          cur_prev = seg_tail
          prev_norm = seg_tail_norm
          last_container_m = None if saw_colon_unknown_ns else seg_m
          last_colon_m = None if saw_colon_unknown_ns else seg_m
          pos = seg_end
          hop_idx += 1
          continue
        return None
      if seg_conn_stripped == ":":
        is_auth_status_tail = (
            not saw_unknown_ns
            and has_auth_status_ctx
            and seg_norm
            in (
                "status",
                "reason",
                "result",
                "state",
            )
        )
        is_known_count_tail = (
            not saw_unknown_ns and seg_norm in _ALL_SAFE_COUNT_KEYS
        )
        if saw_ws_before_seg:
          can_hop_ns = (
              not saw_colon_unknown_ns
              and (
                  is_known_tight_ns
                  or is_auth_status_tail
                  or is_known_count_tail
              )
              and (
                  is_known_tight_ns
                  or is_ns_path
                  or is_title_ns
                  or is_known_count_tail
              )
          )
        else:
          can_hop_ns = (
              is_known_tight_ns
              or is_ns_path
              or is_known_count_tail
              or (tight_eq_ahead and is_tight_ident)
              or (
                  tight_colon_leaf_ahead
                  and is_tight_ident
                  and (
                      is_known_tight_ns
                      or is_title_ns
                      or _is_namespace_colon_path(seg_bare, allow_upper=False)
                      or (
                          seg_bare.islower()
                          and any(c.isalpha() for c in seg_bare)
                      )
                  )
              )
          )
        if can_hop_ns:
          if not (
              is_known_tight_ns or is_auth_status_tail or is_known_count_tail
          ):
            if not saw_ws_before_seg:
              if nl_depth > 0 and not saw_unknown_ns:
                seg_parts = seg_bare.replace(".", "/").split("/")
                is_sub_header_seg = bool(seg_parts) and all(
                    p
                    and not is_sensitive_key(p, is_container=False)
                    and (
                        _is_valid_colon_path_segment(p)
                        or _normalize_key_name(p) in ("metadata", "user")
                    )
                    for p in seg_parts
                )
                if is_sub_header_seg and "/" in seg_bare:
                  slash_tail = seg_bare.rsplit("/", 1)[-1]
                  is_sub_header_seg = _classify_colon_namespace_seg(
                      slash_tail, _normalize_key_name(slash_tail)
                  )[0] or _normalize_key_name(slash_tail) in (
                      "metadata",
                      "user",
                  )
                if is_sub_header_seg:
                  c_val, c_nl = _skip_kv_whitespace(text, seg_end)
                  if (
                      c_nl == 0
                      and c_val < n
                      and text[c_val] in ('"', "'", "\\")
                      and _is_sensitive_header_at(
                          text, c_val, allow_mismatched_quote=True
                      )
                  ):
                    return (
                        text[bare_start : seg_m.end("bare")],
                        seg_conn,
                        c_val,
                        c_nl,
                        seg_end,
                    )
              saw_unknown_ns = True
              saw_colon_unknown_ns = True
              last_container_m = None
              last_colon_m = None
              last_container_can_fallback = False
            has_auth_status_ctx = False
          elif not is_known_tight_ns:
            has_auth_status_ctx = False
          cur_prev = seg_tail
          prev_norm = seg_tail_norm
          last_container_m = None
          if not saw_unknown_ns:
            last_colon_m = seg_m
          last_container_can_fallback = False
          pos = seg_end
          hop_idx += 1
          continue
      if seg_conn_stripped != "=" or (
          last_colon_m is None
          and not (last_container_m is not None and last_container_can_fallback)
      ):
        return None
      break
    else:
      break
  colon_val_nl: tuple[int, int] | None = None
  colon_sens_hit: list[bool] = []

  def _is_colon_sens_at(target_pos: int) -> bool:
    if (
        colon_val_nl is not None
        and target_pos == colon_val_nl[0]
        and colon_sens_hit
    ):
      return colon_sens_hit[0]
    res = _is_sensitive_header_at(
        text,
        target_pos,
        allow_mismatched_quote=True,
    )
    if colon_val_nl is not None and target_pos == colon_val_nl[0]:
      colon_sens_hit.append(res)
    return res

  if last_colon_m is not None:
    colon_end = last_colon_m.end()
    colon_val, colon_nl = _skip_kv_whitespace(text, colon_end)
    colon_val_nl = (colon_val, colon_nl)
    if max_nl_hops > 0 and colon_nl == 1:
      nl_child = _resolve_container_next_line_child(
          text,
          bare_start,
          colon_val,
          cur_prev,
          cur_container,
          max_nl_hops=max_nl_hops - 1,
          head_has_path_sep=True,
          seen_containers=frozenset(seen_containers_set),
          nl_depth=nl_depth + 1,
          out_sensitive_hit=colon_sens_hit,
      )
      if nl_child is not None:
        return nl_child
    if (
        last_container_m is None
        and _has_colon_value_sep(text, colon_end)
        and colon_val < n
    ):
      if (
          colon_nl == 0
          and _CRITICAL_ERROR_MARKERS_RE.match(text, colon_val) is None
      ):
        return (
            text[bare_start : last_colon_m.end("bare")],
            last_colon_m.group("conn"),
            colon_val,
            colon_nl,
            colon_end,
        )
      if colon_nl == 1 and max_nl_hops > 0:
        if text[colon_val] in ("{", "[", "("):
          return (
              text[bare_start : last_colon_m.end("bare")],
              last_colon_m.group("conn"),
              colon_val,
              colon_nl,
              colon_end,
          )
        if _is_colon_sens_at(colon_val):
          if (
              nl_depth == 0
              and colon_val < n
              and text[colon_val] not in ('"', "'", "\\", "{", "[", "(")
          ):
            return (
                None,
                last_colon_m.group("conn"),
                colon_val,
                1,
                colon_end,
            )
          return (
              text[bare_start : last_colon_m.end("bare")],
              last_colon_m.group("conn"),
              colon_val,
              colon_nl,
              colon_end,
          )
        if _is_next_line_raw_or_b64_eq(text, colon_val):
          return (
              text[bare_start : last_colon_m.end("bare")],
              last_colon_m.group("conn"),
              colon_val,
              colon_nl,
              colon_end,
          )
    if (
        last_container_m is not last_colon_m
        and max_nl_hops > 0
        and colon_nl == 1
    ):
      if colon_val < n and text[colon_val] in ("{", "[", "("):
        return (
            text[bare_start : last_colon_m.end("bare")],
            last_colon_m.group("conn"),
            colon_val,
            colon_nl,
            colon_end,
        )
      if _is_colon_sens_at(colon_val):
        if (
            nl_depth == 0
            and colon_val < n
            and text[colon_val] not in ('"', "'", "\\", "{", "[", "(")
        ):
          return (
              None,
              last_colon_m.group("conn"),
              colon_val,
              1,
              colon_end,
          )
        return (
            text[bare_start : last_colon_m.end("bare")],
            last_colon_m.group("conn"),
            colon_val,
            colon_nl,
            colon_end,
        )
  if last_container_m is not None and last_container_can_fallback:
    c_end = last_container_m.end()
    if last_container_m is last_colon_m and colon_val_nl is not None:
      c_val, c_nl = colon_val_nl
    else:
      c_val, c_nl = _skip_kv_whitespace(text, c_end)
    if (
        c_nl == 0
        and c_val < n
        and _CRITICAL_ERROR_MARKERS_RE.match(text, c_val) is None
    ) or (c_val < n and text[c_val] in ("{", "[", "(")):
      return (
          text[bare_start : last_container_m.end("bare")],
          last_container_m.group("conn"),
          c_val,
          c_nl,
          c_end,
      )
    if max_nl_hops > 0 and _is_colon_sens_at(c_val):
      if (
          nl_depth == 0
          and c_nl == 1
          and c_val < n
          and text[c_val] not in ('"', "'", "\\", "{", "[", "(")
      ):
        return (
            None,
            last_container_m.group("conn"),
            c_val,
            1,
            c_end,
        )
      return (
          text[bare_start : last_container_m.end("bare")],
          last_container_m.group("conn"),
          c_val,
          c_nl,
          c_end,
      )
    if (
        c_nl == 1
        and max_nl_hops > 0
        and c_val < n
        and (
            text[c_val] in ('"', "'")
            or _starts_with_odd_escaped_quote(text, c_val)
            or _is_next_line_raw_or_b64_eq(text, c_val)
        )
    ):
      return (
          text[bare_start : last_container_m.end("bare")],
          last_container_m.group("conn"),
          c_val,
          c_nl,
          c_end,
      )
  return None


def _resolve_bare_or_path_kv(
    text: str,
    match: re.Match[str],
    *,
    max_nl_hops: int = 3,
    allow_eq_nl_check: bool = True,
) -> tuple[str | None, str, int, int, int]:
  """Resolves a bare or colon/slash-chained KV header from ``match``.

  Returns ``(matched_key, conn_text, val_start, nl_count, match_end)``.
  """
  n = len(text)
  match_end = match.end()
  conn_text = match.group("conn")
  head_bare = match.group("bare") or ""
  head_facts = _get_bare_head_facts(head_bare)
  conn_is_colon = _is_json_colon_connector(conn_text)
  head_cont = head_facts.head_cont if conn_is_colon else ""
  is_head_container_colon = bool(head_cont)
  if (
      is_head_container_colon
      and match_end < n
      and text[match_end] not in ("\n", "\r")
  ):
    init_seg_pos = -1
    if text[match_end] in _PATH_SEG_START_CHARS:
      init_seg_pos = match_end
    elif (
        text[match_end] == " "
        and match_end + 1 < n
        and text[match_end + 1] in _PATH_SEG_START_CHARS
    ):
      init_seg_pos = match_end + 1
    elif (
        text[match_end] in (" ", "\t")
        or text[match_end] in _NON_ASCII_UNICODE_HWS
    ):
      ws_val_start, ws_nl_count = _skip_kv_whitespace(text, match_end)
      if (
          ws_nl_count == 0
          and ws_val_start < n
          and text[ws_val_start] in _PATH_SEG_START_CHARS
      ):
        init_seg_pos = ws_val_start
    if init_seg_pos >= 0:
      init_seg_m = _BARE_KV_RE.match(
          text, init_seg_pos, min(n, init_seg_pos + 256)
      )
      if init_seg_m is not None and init_seg_m.start("bare") == init_seg_pos:
        cont_res = _resolve_container_continuation(
            text,
            match.start("bare"),
            match_end,
            head_facts.tail,
            head_cont,
            max_nl_hops=max_nl_hops,
            head_has_path_sep=head_facts.has_sep or conn_text != ":",
            head_has_unknown_ns=head_facts.head_has_unknown_ns,
            initial_seg_m=init_seg_m,
            allow_eq_nl_check=allow_eq_nl_check,
        )
        if cont_res is not None:
          return cont_res
  elif (
      not head_facts.is_cookie_head
      and not head_cont
      and conn_is_colon
      and not head_facts.is_sens_false
      and not head_facts.is_multiword_tail
      and head_facts.lower_bare != "token"
      and not (
          conn_text == ":"
          and match_end < n
          and text[match_end] in _PATH_SEG_START_CHARS
      )
  ):
    if (
        match_end + 1 < n
        and text[match_end] == " "
        and not text[match_end + 1].isspace()
        and text[match_end + 1] != "\\"
    ):
      val_start = match_end + 1
      nl_count = 0
    elif (
        match_end < n
        and not text[match_end].isspace()
        and text[match_end] not in "{[(\\"
    ):
      val_start = match_end
      nl_count = 0
    else:
      val_start, nl_count = _skip_kv_whitespace(text, match_end)
    if not (
        val_start < n
        and text[val_start] in ("{", "[", "(")
        and head_facts.is_sens_true
    ):
      return None, conn_text, val_start, nl_count, match_end
  elif (
      not head_facts.is_cookie_head
      and not is_head_container_colon
      and conn_is_colon
      and match_end < n
      and text[match_end] not in ("\n", "\r")
  ):
    acc_sensitive = is_sensitive_key(head_bare, is_container=False)
    is_compound_parent = _is_compound_container_parent(head_bare)
    can_chain = conn_text == ":" and text[match_end] in _PATH_SEG_START_CHARS
    if not can_chain and acc_sensitive:
      if text[match_end] in _PATH_SEG_START_CHARS:
        can_chain = True
      elif (
          text[match_end] in (" ", "\t")
          or text[match_end] in _NON_ASCII_UNICODE_HWS
      ):
        ws_val_start, ws_nl_count = _skip_kv_whitespace(text, match_end)
        can_chain = (
            ws_nl_count == 0
            and ws_val_start < n
            and text[ws_val_start] in _PATH_SEG_START_CHARS
        )
    if can_chain:
      bare_start = match.start("bare")
      prev_seg = head_bare
      last_m: re.Match[str] = match
      chained = False
      saw_ns_hop = False
      saw_tight_unknown_ns = _has_unknown_path_segment(head_bare)
      unknown_tight_ns_hops = 0
      ns_hops = 0
      orig_head_has_container_ctx = acc_sensitive and any(
          tok in head_facts.norm_head for tok in _SENSITIVE_CONTAINER_CTX_TOKS
      )
      has_auth_status_ctx = (
          not saw_tight_unknown_ns
          and acc_sensitive
          and any(
              tok in head_facts.norm_head for tok in _AUTH_STATUS_CONTAINER_TOKS
          )
      )
      ctx_container = (
          "auth"
          if acc_sensitive
          and any(
              tok in head_facts.norm_head for tok in _SENSITIVE_CHAIN_CTX_TOKS
          )
          else ""
      )
      cur = match_end
      last_seen_end = match_end
      last_seen_conn = conn_text
      while cur < n:
        saw_ws_before_seg = False
        if acc_sensitive:
          while cur < n and (
              text[cur] in (" ", "\t") or text[cur] in _NON_ASCII_UNICODE_HWS
          ):
            cur += 1
            saw_ws_before_seg = True
        if cur >= n or text[cur] not in _PATH_SEG_START_CHARS:
          break
        seg_m = _BARE_KV_RE.match(text, cur, min(n, cur + 256))
        if seg_m is None or seg_m.start("bare") != cur:
          break
        seg_bare = seg_m.group("bare") or ""
        seg_conn = seg_m.group("conn")
        seg_conn_stripped = seg_conn.strip()
        seg_end = seg_m.end()
        if (
            seg_end < n
            and not text[seg_end].isspace()
            and text[seg_end] not in "{[(\\"
        ):
          seg_is_container = False
        else:
          seg_val_start, _ = _skip_kv_whitespace(text, seg_end)
          seg_is_container = seg_val_start < n and text[seg_val_start] in (
              "{",
              "[",
              "(",
          )
        if acc_sensitive:
          norm_seg = _normalize_key_name(seg_bare)
          head_has_sep = (
              "/" in prev_seg
              or "." in prev_seg
              or last_seen_conn != ":"
              or chained
              or saw_ns_hop
          )
          is_tight_no_ws_head = not head_has_sep and not saw_ws_before_seg
          seg_is_metadata = norm_seg in _SAFE_CONTAINER_METADATA_KEYS
          seg_is_diag_exact = norm_seg in _SAFE_DIAGNOSTIC_SCALAR_KEYS
          seg_is_diag_suffix = norm_seg.endswith(_SAFE_SCALAR_KEY_SUFFIXES)
          seg_is_diag = seg_is_diag_exact or seg_is_diag_suffix
          seg_allows_eq_safe_tail = (
              seg_is_diag_exact
              or seg_is_metadata
              or (seg_is_diag_suffix and not is_tight_no_ws_head)
          )
          seg_is_safe_tail = not seg_is_container and (
              (
                  seg_is_diag
                  and seg_conn_stripped == ":"
                  and _has_colon_value_sep(text, seg_end)
              )
              or (
                  seg_allows_eq_safe_tail
                  and seg_conn_stripped == "="
                  and _has_eq_value(
                      text, seg_end, allow_nl_header_check=allow_eq_nl_check
                  )
              )
          )
          if (
              not saw_tight_unknown_ns
              and seg_is_safe_tail
              and not is_sensitive_key(
                  seg_bare if seg_is_metadata else f"{prev_seg}:{seg_bare}",
                  is_container=seg_is_container,
              )
          ):
            return None, seg_conn, seg_end, 0, seg_end
          prev_tail = prev_seg.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
          prev_tail_norm = _normalize_key_name(prev_tail)
          if seg_conn_stripped == "=" and _has_eq_value(
              text, seg_end, allow_nl_header_check=allow_eq_nl_check
          ):
            seg_is_sens_leaf = is_sensitive_key(seg_bare, is_container=False)
            seg_bare_norm = _normalize_key_name(seg_bare)
            seg_is_safe_eq_leaf = not seg_is_sens_leaf and (
                seg_is_diag
                or seg_bare_norm in _ALL_SAFE_COUNT_KEYS
                or seg_bare_norm in ("status", "reason", "result", "state")
            )
            if not (saw_tight_unknown_ns and seg_is_safe_eq_leaf) and (
                seg_is_sens_leaf
                or _is_canonical_colon_key_segment(
                    prev_tail,
                    seg_bare,
                    allow_suffix=True,
                    container_seg=ctx_container,
                )
                or (
                    (not saw_tight_unknown_ns or not saw_ws_before_seg)
                    and not (
                        _is_scalar_cred_parent(prev_tail)
                        and not text[last_m.end() : seg_m.start()].strip()
                    )
                    and _is_explicit_container_eq_leaf(
                        seg_bare,
                        seg_conn,
                        text,
                        seg_end,
                        prev_tail_norm,
                        allow_nl_header_check=allow_eq_nl_check,
                    )
                )
            ):
              last_m = seg_m
              chained = True
              last_seen_end = seg_end
              last_seen_conn = seg_conn
            break
          tight_eq_ahead = (
              not saw_ws_before_seg
              and seg_conn == ":"
              and _has_tight_eq_leaf_ahead(
                  text,
                  seg_end,
                  seg_bare,
                  max_hops=12,
                  allow_eq_nl_check=allow_eq_nl_check,
              )
          )
          if (
              (not saw_tight_unknown_ns or tight_eq_ahead)
              and seg_conn_stripped == ":"
              and (orig_head_has_container_ctx or tight_eq_ahead)
          ):
            nested_cont = _extract_container_colon_head(seg_bare)
            if nested_cont:
              cont_res = _resolve_container_continuation(
                  text,
                  bare_start,
                  seg_end,
                  seg_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1],
                  nested_cont,
                  max_nl_hops=max_nl_hops,
                  head_has_path_sep=True,
                  head_has_unknown_ns=(
                      saw_tight_unknown_ns
                      or _has_unknown_path_segment(seg_bare)
                  ),
                  allow_eq_nl_check=allow_eq_nl_check,
              )
              if cont_res is not None:
                return cont_res
              if (
                  not saw_tight_unknown_ns
                  and orig_head_has_container_ctx
                  and _has_colon_value_sep(text, seg_end)
              ):
                nc_val, _ = _skip_kv_whitespace(text, seg_end)
                if (
                    nc_val < n
                    and _CRITICAL_ERROR_MARKERS_RE.match(text, nc_val) is None
                ):
                  last_m = seg_m
                  chained = True
                  last_seen_end = seg_end
                  last_seen_conn = seg_conn
                  break
          seg_is_sens_leaf = is_sensitive_key(seg_bare, is_container=False)
          allow_tight_unknown_colon_leaf = (
              saw_tight_unknown_ns
              and not saw_ws_before_seg
              and seg_is_sens_leaf
              and norm_seg not in _SAFE_DIAGNOSTIC_SCALAR_KEYS
              and norm_seg not in _ALL_SAFE_COUNT_KEYS
          )
          allow_unquoted_colon = (
              is_compound_parent or orig_head_has_container_ctx or acc_sensitive
          )
          if (
              (not saw_tight_unknown_ns or allow_tight_unknown_colon_leaf)
              and seg_conn_stripped == ":"
              and _has_colon_value_sep(text, seg_end)
              and (
                  seg_is_sens_leaf
                  or _is_canonical_colon_key_segment(
                      prev_tail,
                      seg_bare,
                      allow_suffix=True,
                      container_seg=ctx_container,
                  )
              )
          ):
            val_s, val_nl = _skip_kv_whitespace(text, seg_end)
            is_quoted_or_container_val = val_s < n and (
                text[val_s] in ('"', "'", "{", "[", "(")
                or _PY_STR_PREFIX_RE.match(text, val_s) is not None
                or _starts_with_odd_escaped_quote(text, val_s)
            )
            is_unquoted_colon_val = (
                not is_quoted_or_container_val
                and _is_valid_unquoted_colon_val(text, seg_end, val_s, val_nl)
            )
            has_distinct_unquoted_colon_leaf = (
                is_unquoted_colon_val
                and norm_seg.replace("_", "")
                != _normalize_key_name(prev_tail).replace("_", "")
            )
            if val_s < n and (
                (
                    allow_tight_unknown_colon_leaf
                    and val_nl == 0
                    and (
                        is_quoted_or_container_val
                        or (
                            allow_unquoted_colon
                            and is_unquoted_colon_val
                            and (
                                is_compound_parent or unknown_tight_ns_hops <= 1
                            )
                        )
                    )
                )
                or (
                    not saw_tight_unknown_ns
                    and (
                        head_has_sep
                        or saw_ws_before_seg
                        or (seg_is_sens_leaf and val_nl == 1)
                        or (
                            is_compound_parent
                            and seg_is_sens_leaf
                            and val_nl == 0
                        )
                        or (
                            acc_sensitive
                            and not saw_ws_before_seg
                            and seg_is_sens_leaf
                            and val_nl == 0
                            and (
                                is_quoted_or_container_val
                                or has_distinct_unquoted_colon_leaf
                            )
                            and _is_canonical_colon_key_segment(
                                prev_tail,
                                seg_bare,
                                allow_suffix=False,
                                container_seg=ctx_container,
                            )
                        )
                    )
                )
            ):
              can_adopt_colon_leaf = False
              if val_nl == 0:
                can_adopt_colon_leaf = (
                    is_quoted_or_container_val
                    or (
                        not saw_tight_unknown_ns
                        and (
                            saw_ns_hop
                            or orig_head_has_container_ctx
                            or is_compound_parent
                        )
                        and _CRITICAL_ERROR_MARKERS_RE.match(text, val_s)
                        is None
                    )
                    or (
                        allow_tight_unknown_colon_leaf
                        and allow_unquoted_colon
                        and is_unquoted_colon_val
                        and (is_compound_parent or unknown_tight_ns_hops <= 1)
                    )
                    or (
                        not saw_tight_unknown_ns
                        and acc_sensitive
                        and not saw_ws_before_seg
                        and seg_is_sens_leaf
                        and has_distinct_unquoted_colon_leaf
                        and _is_canonical_colon_key_segment(
                            prev_tail,
                            seg_bare,
                            allow_suffix=False,
                            container_seg=ctx_container,
                        )
                    )
                )
              elif (
                  val_nl == 1
                  and max_nl_hops > 0
                  and (saw_ws_before_seg or ctx_container != "")
              ):
                can_adopt_colon_leaf = (
                    is_quoted_or_container_val
                    or _is_sensitive_header_at(
                        text, val_s, allow_mismatched_quote=True
                    )
                    or _is_next_line_raw_or_b64_eq(text, val_s)
                )
              if can_adopt_colon_leaf:
                last_m = seg_m
                chained = True
                last_seen_end = seg_end
                last_seen_conn = seg_conn
                break
          is_known_tight_ns, is_title_ns = _classify_colon_namespace_seg(
              seg_bare, norm_seg
          )
          is_sens_hop_seg = (
              is_sensitive_key(seg_bare, is_container=True) or seg_is_sens_leaf
          )
          tight_colon_leaf_ahead = (
              not saw_ws_before_seg
              and seg_conn == ":"
              and _has_tight_colon_sens_leaf_ahead(
                  text,
                  seg_end,
                  max_hops=8,
                  allow_unquoted=allow_unquoted_colon,
                  unquoted_unknown_budget=(
                      8
                      if is_compound_parent
                      else max(
                          0,
                          1
                          - unknown_tight_ns_hops
                          - (
                              0 if (is_known_tight_ns or is_sens_hop_seg) else 1
                          ),
                      )
                  ),
              )
          )
          is_auth_status_tail = (
              not saw_tight_unknown_ns
              and has_auth_status_ctx
              and norm_seg
              in (
                  "status",
                  "reason",
                  "result",
                  "state",
              )
          )
          is_tight_eq_hop = tight_eq_ahead and _is_tight_colon_ident(seg_bare)
          is_tight_colon_hop = (
              tight_colon_leaf_ahead
              and _is_tight_colon_ident(seg_bare)
              and (
                  is_known_tight_ns
                  or is_title_ns
                  or is_sens_hop_seg
                  or _is_namespace_colon_path(seg_bare, allow_upper=False)
                  or (seg_bare.islower() and any(c.isalpha() for c in seg_bare))
              )
          )
          is_known_count_bare = (
              not saw_tight_unknown_ns and norm_seg in _ALL_SAFE_COUNT_KEYS
          )
          if (
              ns_hops
              < (12 if tight_eq_ahead else (8 if tight_colon_leaf_ahead else 4))
              and not (saw_tight_unknown_ns and saw_ws_before_seg)
              and seg_conn_stripped == ":"
              and (
                  is_tight_eq_hop
                  or is_tight_colon_hop
                  or is_known_count_bare
                  or not seg_is_sens_leaf
              )
              and (
                  is_tight_eq_hop
                  or is_tight_colon_hop
                  or is_known_tight_ns
                  or is_known_count_bare
                  or (is_auth_status_tail and saw_ws_before_seg)
                  or (
                      not saw_ws_before_seg
                      and acc_sensitive
                      and (seg_bare.islower() or is_title_ns)
                  )
              )
              and (
                  is_tight_eq_hop
                  or is_tight_colon_hop
                  or is_known_tight_ns
                  or is_known_count_bare
                  or _is_namespace_colon_path(seg_bare, allow_upper=True)
                  or (
                      is_title_ns
                      and (
                          is_known_tight_ns
                          or is_auth_status_tail
                          or (not saw_ws_before_seg and ctx_container != "")
                      )
                  )
              )
          ):
            is_known_count_tail = (
                not saw_tight_unknown_ns
                and _normalize_key_name(seg_bare) in _ALL_SAFE_COUNT_KEYS
            )
            if not (
                is_known_tight_ns or is_auth_status_tail or is_known_count_tail
            ):
              has_auth_status_ctx = False
              if not saw_ws_before_seg:
                saw_tight_unknown_ns = True
                if not is_sens_hop_seg:
                  unknown_tight_ns_hops += 1
                last_m = match
                chained = False
            elif not is_known_tight_ns:
              has_auth_status_ctx = False
            prev_seg = seg_bare
            cur = seg_end
            last_seen_end = seg_end
            last_seen_conn = seg_conn
            saw_ns_hop = True
            ns_hops += 1
            if is_known_tight_ns and not saw_tight_unknown_ns:
              if seg_end < n and text[seg_end] in (" ", "\t"):
                val_s, val_nl = _skip_kv_whitespace(text, seg_end)
                if (
                    val_nl == 0
                    and val_s < n
                    and _CRITICAL_ERROR_MARKERS_RE.match(text, val_s) is None
                ):
                  last_m = seg_m
                  chained = True
              elif max_nl_hops > 0:
                val_s, val_nl = _skip_kv_whitespace(text, seg_end)
                if (
                    val_nl == 1
                    and val_s < n
                    and (
                        text[val_s] in ('"', "'", "{", "[", "(")
                        or _starts_with_odd_escaped_quote(text, val_s)
                        or _is_sensitive_header_at(
                            text, val_s, allow_mismatched_quote=True
                        )
                        or (
                            _is_next_line_raw_or_b64_eq(text, val_s)
                            and _CRITICAL_ERROR_MARKERS_RE.match(text, val_s)
                            is None
                        )
                    )
                ):
                  last_m = seg_m
                  chained = True
            elif (
                (is_auth_status_tail or is_known_count_tail)
                and not saw_tight_unknown_ns
                and seg_end < n
                and text[seg_end] in (" ", "\t")
            ):
              val_s, val_nl = _skip_kv_whitespace(text, seg_end)
              if (
                  val_nl == 0
                  and val_s < n
                  and _CRITICAL_ERROR_MARKERS_RE.match(text, val_s) is None
              ):
                last_m = seg_m
                chained = True
            continue
          break
        seg_norm_full = _normalize_key_name(seg_bare)
        allow_tight_sens_leaf = (
            not saw_ws_before_seg
            and not seg_is_container
            and seg_norm_full not in _ALL_SAFE_COUNT_KEYS
            and is_sensitive_key(seg_bare, is_container=False)
            and _is_canonical_colon_key_segment(
                prev_seg,
                seg_bare,
                allow_suffix=True,
                container_seg=ctx_container,
            )
        )
        if (
            not saw_tight_unknown_ns
            and is_sensitive_key(
                f"{prev_seg}:{seg_bare}", is_container=seg_is_container
            )
        ) or allow_tight_sens_leaf:
          acc_sensitive = True
          active_container = _extract_container_colon_head(seg_bare)
          orig_head_has_container_ctx = any(
              tok in seg_norm_full for tok in _SENSITIVE_CONTAINER_CTX_TOKS
          )
          has_auth_status_ctx = any(
              tok in seg_norm_full for tok in _AUTH_STATUS_CONTAINER_TOKS
          )
          ctx_container = (
              "auth"
              if any(tok in seg_norm_full for tok in _SENSITIVE_CHAIN_CTX_TOKS)
              else ""
          )
          last_m = seg_m
          prev_seg = seg_bare
          chained = True
          cur = seg_end
          last_seen_end = seg_end
          last_seen_conn = seg_conn
          if active_container and seg_conn_stripped == ":":
            prev_tail = seg_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
            cont_res = _resolve_container_continuation(
                text,
                bare_start,
                seg_end,
                prev_tail,
                active_container,
                max_nl_hops=max_nl_hops,
                head_has_path_sep=True,
                head_has_unknown_ns=_has_unknown_path_segment(seg_bare),
            )
            if cont_res is not None:
              return cont_res
            if max_nl_hops > 0:
              c_val, c_nl = _skip_kv_whitespace(text, seg_end)
              if c_nl == 1:
                nl_child = _resolve_container_next_line_child(
                    text,
                    bare_start,
                    c_val,
                    prev_tail,
                    active_container,
                    max_nl_hops=max_nl_hops - 1,
                    head_has_path_sep=True,
                    seen_containers=frozenset(
                        {_normalize_key_name(active_container)}
                    ),
                    nl_depth=1,
                )
                if nl_child is not None:
                  return nl_child
                if c_val < n and (
                    text[c_val] in ("{", "[", "(")
                    or _is_sensitive_header_at(
                        text,
                        c_val,
                        allow_mismatched_quote=True,
                    )
                ):
                  return (
                      text[bare_start : seg_m.end("bare")],
                      seg_conn,
                      c_val,
                      c_nl,
                      seg_end,
                  )
            break
          if seg_conn != ":":
            break
        else:
          prev_seg = seg_bare
          cur = seg_end
          last_seen_end = seg_end
          last_seen_conn = seg_conn
          if seg_conn != ":":
            break
      if acc_sensitive and chained:
        full_key = text[bare_start : last_m.end("bare")]
        final_conn = last_m.group("conn")
        final_end = last_m.end()
        chain_val_start, chain_nl_count = _skip_kv_whitespace(text, final_end)
        return (
            full_key,
            final_conn,
            chain_val_start,
            chain_nl_count,
            final_end,
        )
      if not acc_sensitive and last_seen_end > match_end:
        return None, last_seen_conn, last_seen_end, 0, last_seen_end
  if (
      match_end + 1 < n
      and text[match_end] == " "
      and not text[match_end + 1].isspace()
      and text[match_end + 1] not in "\\{[("
  ):
    val_start = match_end + 1
    nl_count = 0
    is_container = False
  elif (
      match_end < n
      and not text[match_end].isspace()
      and text[match_end] not in "{[(\\"
  ):
    val_start = match_end
    nl_count = 0
    is_container = False
  else:
    val_start, nl_count = _skip_kv_whitespace(text, match_end)
    is_container = val_start < n and text[val_start] in ("{", "[", "(")
  if (
      not is_container
      and nl_count == 0
      and len(head_bare) <= 128
      and head_facts.is_sens_false
      and head_facts.lower_bare != "token"
      and not text[match.start() : match.start("bare")].startswith("/")
  ):
    return head_bare, conn_text, val_start, 0, match_end
  matched_key = _extract_bare_kv_key(text, match, is_container=is_container)
  if max_nl_hops > 0 and matched_key is not None and nl_count == 1:
    if is_head_container_colon:
      prev_tail = head_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
      active_container = _extract_container_colon_head(head_bare)
      nl_child = _resolve_container_next_line_child(
          text,
          match.start("bare"),
          val_start,
          prev_tail,
          active_container,
          max_nl_hops=max_nl_hops - 1,
          head_has_path_sep=(
              "." in head_bare or "/" in head_bare or conn_text != ":"
          ),
          seen_containers=frozenset({_normalize_key_name(active_container)}),
          nl_depth=1,
      )
      if nl_child is not None:
        return nl_child
    elif (
        conn_text == ":"
        and is_sensitive_key(head_bare, is_container=True)
        and val_start < n
        and text[val_start] in _PATH_SEG_START_CHARS
    ):
      nl_m = _BARE_KV_RE.match(text, val_start, min(n, val_start + 256))
      prev_tail = head_bare.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
      if (
          nl_m is not None
          and nl_m.start("bare") == val_start
          and _is_explicit_container_eq_leaf(
              nl_m.group("bare") or "",
              nl_m.group("conn"),
              text,
              nl_m.end(),
              _normalize_key_name(prev_tail),
          )
      ):
        nl_child = _resolve_container_next_line_child(
            text,
            match.start("bare"),
            val_start,
            prev_tail,
            head_bare,
            max_nl_hops=max_nl_hops - 1,
            head_has_path_sep="." in head_bare or "/" in head_bare,
            seen_containers=frozenset({_normalize_key_name(head_bare)}),
            nl_depth=1,
        )
        if nl_child is not None:
          return nl_child
  return matched_key, conn_text, val_start, nl_count, match_end


def _has_closed_quoted_or_container_value_at(text: str, val_start: int) -> bool:
  """Returns True when ``val_start`` starts a container or closed quoted val."""
  n = len(text)
  if val_start >= n:
    return False
  ch0 = text[val_start]
  if ch0 in ("{", "[", "("):
    return True
  if ch0 in ('"', "'"):
    return _scan_same_line_quote_end(text, val_start) is not None
  lead_bs = 0
  while val_start + lead_bs < n and text[val_start + lead_bs] == "\\":
    lead_bs += 1
  if lead_bs > 0 and lead_bs % 2 == 1 and val_start + lead_bs < n:
    quote_ch = text[val_start + lead_bs]
    if quote_ch == '"':
      end_tok, _, _ = _scan_same_line_escaped_dq_end(
          text, val_start + lead_bs - 1, lead_bs=lead_bs
      )
      return end_tok is not None
    if quote_ch == "'":
      close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
      idx = val_start + lead_bs + 1
      while idx < n:
        ch = text[idx]
        if ch in ("\r", "\n"):
          return False
        if ch == "\\":
          bs = 0
          while idx + bs < n and text[idx + bs] == "\\":
            bs += 1
          if idx + bs < n and text[idx + bs] == "'":
            if bs % period == close_mod:
              return True
            if ((bs + 1) & -(bs + 1)) < low_zero:
              return False
            idx += bs + 1
            continue
          idx += bs
          continue
        if ch == "'":
          return False
        idx += 1
  return False


def _is_valid_mismatched_quoted_header_key(decoded_key: str) -> bool:
  """Returns True when a mismatched-quote decoded key is a canonical header."""
  stripped = decoded_key.strip()
  if not stripped:
    return False
  parts: list[str] = []
  seg_start = 0
  for idx, ch in enumerate(stripped):
    if ch in (":", "/", "."):
      if idx == seg_start:
        return False
      parts.append(stripped[seg_start:idx])
      seg_start = idx + 1
  if seg_start == len(stripped):
    return False
  parts.append(stripped[seg_start:])
  if len(parts) >= 2:
    if not all(
        (p[0].isalnum() or p[0] == "_")
        and all(c.isalnum() or c in "_-" for c in p)
        for p in parts[:-1]
    ):
      return False
    leaf = parts[-1]
  else:
    leaf = parts[0]
  words = leaf.split(" ")
  if not (1 <= len(words) <= 8) or not all(words):
    return False
  if not (words[0][0].isalpha() or words[0][0] == "_"):
    return False
  if not any(c.isalpha() for c in leaf):
    return False
  for w in words:
    if not (
        (w[0].isalnum() or w[0] == "_")
        and all(c.isalnum() or c in "_-" for c in w)
    ):
      return False
  return True


def _is_structural_mismatched_lookalike(
    text: str,
    val_start: int,
    *,
    inner_end_tok: int | None = None,
    inner_close_start: int | None = None,
) -> bool:
  """Returns True when a mismatched-quote value is a structural lookalike."""
  n = len(text)
  if (
      inner_end_tok is not None
      and inner_close_start is not None
      and val_start < inner_close_start
  ):
    end_scan = min(inner_close_start, n)
    depth = 0
    in_single = False
    has_sep = False
    i = val_start
    while i < end_scan:
      ch = text[i]
      if ch == "\\":
        i += 2
        continue
      if in_single:
        if ch == "'":
          in_single = False
      elif ch == "'":
        in_single = True
      elif ch in ("(", "[", "{"):
        depth += 1
      elif ch in (")", "]", "}"):
        if depth == 0:
          if ch in ("]", "}"):
            has_sep = True
            break
        else:
          depth -= 1
      elif ch == "," and depth == 0:
        has_sep = True
        break
      i += 1
    if (
        not has_sep
        and _CRITICAL_ERROR_MARKERS_RE.search(text, val_start, end_scan) is None
    ):
      return True
  if (
      inner_end_tok is not None
      and val_start == inner_close_start
      and val_start < n
      and (
          text[val_start] in ('"', "'")
          or _starts_with_odd_escaped_quote(text, val_start)
      )
      and not _has_closed_quoted_or_container_value_at(text, val_start)
  ):
    if text[val_start] in ('"', "'"):
      q_after = val_start + 1
    else:
      bs = 0
      while val_start + bs < n and text[val_start + bs] == "\\":
        bs += 1
      q_after = val_start + bs + 1
    r = q_after
    while r < n and text[r] in (" ", "\t"):
      r += 1
    if r >= n or text[r] in ("\r", "\n"):
      return True
    tok_end = r
    while tok_end < n and (text[tok_end].isalnum() or text[tok_end] == "_"):
      tok_end += 1
    tok_r = text[r:tok_end]
    if tok_r and _CRITICAL_ERROR_MARKERS_RE.fullmatch(tok_r) is not None:
      after = tok_end
      while after < n and text[after] in (" ", "\t"):
        after += 1
      if after >= n or text[after] in ("\r", "\n", ",", "}", "]", '"'):
        return True
  return False


def _has_plain_json_string_continuation_close(
    text: str,
    line_end: int,
    *,
    quote_char: str = '"',
) -> tuple[bool, bool]:
  """Returns ``(found_close, reached_eof)`` for a JSON string continuation."""
  n = len(text)
  cont_memo = _ENCLOSING_CONT_MEMO.get()
  visited: list[tuple[int, bool]] = []
  seen_sensitive_hdr = False

  def _finish_cont(found: bool, eof: bool) -> tuple[bool, bool]:
    if cont_memo is not None:
      for l_pos, l_hdr in visited:
        cont_memo[(False, 0, quote_char, l_pos, l_hdr)] = (found, eof)
    return found, eof

  q = line_end
  while q < n:
    while q < n and text[q] in ("\r", "\n", " ", "\t"):
      q += 1
    if q >= n:
      return _finish_cont(False, not seen_sensitive_hdr)
    ckey = (False, 0, quote_char, q, seen_sensitive_hdr)
    if cont_memo is not None and ckey in cont_memo:
      return _finish_cont(*cont_memo[ckey])
    visited.append((q, seen_sensitive_hdr))
    if (
        (
            text[q] in ("}", "]")
            and _is_outer_json_after_brace(text, q + 1, is_escaped=False)
        )
        or (
            text[q] == ","
            and _is_json_comma_member_sep(text, q, is_escaped_dq=False)
        )
        or (
            text[q] == quote_char
            and _quote_opens_kv_at(
                text, q, escaped_dq=False, allow_semicolon_key=True
            )
        )
    ):
      return _finish_cont(False, False)
    seen_sensitive_hdr = seen_sensitive_hdr or _is_sensitive_header_at(
        text, q, allow_mismatched_quote=False
    )
    nl_pos = text.find("\n", q)
    if nl_pos != -1:
      cr_pos = text.find("\r", q, nl_pos)
      seg_end = cr_pos if cr_pos != -1 else nl_pos
    else:
      cr_pos = text.find("\r", q)
      seg_end = cr_pos if cr_pos != -1 else n
    search_from = q
    while True:
      q_pos = text.find(quote_char, search_from, seg_end)
      if q_pos == -1:
        break
      if (
          q_pos > 0
          and text[q_pos - 1] == "\\"
          and _count_backslashes_ending_at(text, q_pos - 1) % 2 == 1
      ):
        search_from = q_pos + 1
        continue
      r = q_pos + 1
      if not seen_sensitive_hdr:
        while r < n and text[r] in (" ", "\t"):
          r += 1
        if r >= n or text[r] in (",", "}", "]", "\r", "\n"):
          return _finish_cont(True, False)
      else:
        while r < n and text[r] in (" ", "\t", "\r", "\n"):
          r += 1
        if r < n and (
            (
                text[r] == ","
                and _is_json_comma_member_sep(text, r, is_escaped_dq=False)
            )
            or (
                text[r] in ("}", "]")
                and _is_outer_json_after_brace(text, r + 1, is_escaped=False)
            )
        ):
          return _finish_cont(True, False)
        if r > seg_end:
          break
      search_from = r
    if seg_end >= n:
      return _finish_cont(False, not seen_sensitive_hdr)
    q = seg_end + 1
  return _finish_cont(False, not seen_sensitive_hdr)


def _is_escaped_json_close_tail(
    text: str, pos: int, n: int, *, nl_bs: int
) -> bool:
  """Returns True if ``pos`` begins a valid tail after a closing quote."""
  r = pos
  r_limit = min(n, pos + 256)
  while r < r_limit and text[r] in (" ", "\t"):
    r += 1
  if r >= n:
    return True
  if r < r_limit and text[r] in (",", "}", "]", "\r", "\n"):
    return True
  if r + nl_bs < n and text[r] == "\\":
    bs = 0
    while r + bs < r_limit and text[r + bs] == "\\":
      bs += 1
    if (bs == 1 or bs == nl_bs) and r + bs < n and text[r + bs] in ("n", "r"):
      return True
  return False


def _is_outer_json_after_brace(
    text: str,
    pos: int,
    *,
    is_escaped: bool,
    allow_sensitive_header: bool = False,
    allow_open_brace: bool = True,
    nl_bs: int = 1,
    allow_open_bracket: bool = True,
) -> bool:
  """Returns True if ``pos`` after ``}``/``]`` looks like outer JSON."""
  n = len(text)
  p = pos
  while p < n:
    ch = text[p]
    if ch in (" ", "\t", "\r", "\n"):
      p += 1
      continue
    if is_escaped and ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if (
          (bs % 2 == 1 or bs == nl_bs)
          and p + bs < n
          and text[p + bs] in ("n", "r")
      ):
        p += bs + 1
        continue
    break
  if p >= n or text[p] in ("}", "]", ","):
    return True
  if allow_open_bracket and text[p] == "[":
    return True
  if allow_open_brace and text[p] == "{":
    return True
  return allow_sensitive_header and _is_sensitive_header_at(
      text, p, allow_mismatched_quote=False
  )


def _is_json_comma_member_sep(
    text: str, comma_pos: int, *, is_escaped_dq: bool, nl_bs: int = 1
) -> bool:
  """Returns True when a comma at ``comma_pos`` separates JSON/dict members."""
  n = len(text)
  k = comma_pos + 1
  while k < n and text[k] in (" ", "\t"):
    k += 1
  if k < n and text[k] in ("\r", "\n"):
    if text[k] == "\r" and k + 1 < n and text[k + 1] == "\n":
      k += 2
    else:
      k += 1
  elif is_escaped_dq and k < n and text[k] == "\\":
    bs = 0
    while k + bs < n and text[k + bs] == "\\":
      bs += 1
    if (
        (bs % 2 == 1 or bs == nl_bs)
        and k + bs < n
        and text[k + bs] in ("n", "r")
    ):
      ch_nl = text[k + bs]
      k += bs + 1
      if ch_nl == "r" and k < n and text[k] == "\\":
        bs2 = 0
        while k + bs2 < n and text[k + bs2] == "\\":
          bs2 += 1
        if (
            (bs2 % 2 == 1 or bs2 == nl_bs)
            and k + bs2 < n
            and text[k + bs2] == "n"
        ):
          k += bs2 + 1
  while k < n and text[k] in (" ", "\t"):
    k += 1
  if k >= n:
    return False
  if text[k] in ("}", "]"):
    return _is_outer_json_after_brace(
        text, k + 1, is_escaped=is_escaped_dq, nl_bs=nl_bs
    )
  if is_escaped_dq:
    if text[k] == "\\":
      bs = 0
      while k + bs < n and text[k + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and k + bs < n:
        if text[k + bs] == '"':
          return _quote_opens_kv_at(
              text, k + bs - 1, escaped_dq=True, allow_semicolon_key=True
          )
        if text[k + bs] == "'":
          found = _scan_mismatched_quote_key_kv(text, k + bs + 1)
          return (
              found is not None
              and text[found[1]] == "\\"
              and found[2].start() - found[1] == 2
          )
    if text[k] in ('"', "'") and _quote_opens_kv_at(
        text, k, escaped_dq=False, allow_semicolon_key=True
    ):
      return True
    return False
  return text[k] in ('"', "'") and _quote_opens_kv_at(
      text, k, escaped_dq=False, allow_semicolon_key=True
  )


def _scan_same_line_escaped_sq_end(
    text: str,
    after_open: int,
    *,
    close_mod: int,
    period: int,
    low_zero: int,
    nl_bs: int,
) -> int | None:
  """Returns index after matching-level escaped single quote on the same line."""
  n = len(text)
  nl_pos = text.find("\n", after_open)
  if nl_pos != -1:
    cr_pos = text.find("\r", after_open, nl_pos)
    line_end = cr_pos if cr_pos != -1 else nl_pos
  else:
    cr_pos = text.find("\r", after_open)
    line_end = cr_pos if cr_pos != -1 else n
  cur = after_open
  bs_pos = text.find("\\", cur, line_end)
  q_pos = text.find("'", cur, line_end)
  while cur < line_end:
    if bs_pos != -1 and bs_pos < cur:
      bs_pos = text.find("\\", cur, line_end)
    if q_pos != -1 and q_pos < cur:
      q_pos = text.find("'", cur, line_end)
    if bs_pos == -1 and q_pos == -1:
      return None
    if q_pos != -1 and (bs_pos == -1 or q_pos < bs_pos):
      return None
    bs = 0
    while bs_pos + bs < line_end and text[bs_pos + bs] == "\\":
      bs += 1
    if bs_pos + bs < line_end and text[bs_pos + bs] == "'":
      if bs % period == close_mod:
        return bs_pos + bs + 1
      if ((bs + 1) & -(bs + 1)) < low_zero:
        return None
      cur = bs_pos + bs + 1
      continue
    if (
        (bs == 1 or bs == nl_bs)
        and bs_pos + bs < line_end
        and text[bs_pos + bs] in ("n", "r")
    ):
      return None
    cur = min(line_end, bs_pos + (bs if bs % 2 == 0 else bs + 1))
  return None


def _is_enclosing_json_string_literal(
    text: str,
    val_start: int,
    *,
    is_escaped_dq: bool,
    lead_bs: int = 0,
    quote_char: str = '"',
    enclosing_fail_from: dict[tuple[bool, int, str], int] | None = None,
    allow_same_line: bool = True,
) -> bool:
  """Returns True when a mismatched header sits inside a JSON string value."""
  n = len(text)
  if val_start >= n:
    return False
  key = (
      is_escaped_dq,
      lead_bs if allow_same_line else -(lead_bs + 1),
      quote_char,
  )
  if enclosing_fail_from is not None and val_start >= enclosing_fail_from.get(
      key, n + 1
  ):
    return False
  alt_q = "'" if quote_char == '"' else '"'
  if not is_escaped_dq:
    nl_pos = text.find("\n", val_start)
    if nl_pos != -1:
      cr_pos = text.find("\r", val_start, nl_pos)
      line_end = cr_pos if cr_pos != -1 else nl_pos
    else:
      cr_pos = text.find("\r", val_start)
      line_end = cr_pos if cr_pos != -1 else n
    p = val_start
    if text[val_start] == quote_char:
      r = val_start + 1
      while r < line_end and text[r] in (" ", "\t"):
        r += 1
      if allow_same_line and r < line_end and text[r] in (",", "}", "]"):
        return True
      v_end = _scan_same_line_quote_end(text, val_start)
      if v_end is not None and v_end <= line_end:
        p = v_end
        while p < line_end and text[p] in (" ", "\t"):
          p += 1
        if p == line_end:
          if line_end >= n:
            return False
        elif text[p] in ("}", "]"):
          if allow_same_line and _is_outer_json_after_brace(
              text, p + 1, is_escaped=False
          ):
            return False
          p += 1
        elif text[p] == ",":
          if allow_same_line and _is_json_comma_member_sep(
              text, p, is_escaped_dq=False
          ):
            return False
          p += 1
        else:
          p = v_end
      else:
        if r >= line_end:
          if allow_same_line:
            return True
          if line_end >= n:
            return False
          p = line_end
        else:
          p = val_start + 1
    line1_start = p
    in_alt_q = False
    saw_alt_q = False
    depth = 0
    while p < line_end:
      ch = text[p]
      if ch == "\\":
        p += 2
        continue
      if ch == alt_q:
        in_alt_q = not in_alt_q
        saw_alt_q = True
        p += 1
        continue
      if not in_alt_q:
        if ch == quote_char:
          if allow_same_line:
            return True
          r = p + 1
          while r < line_end and text[r] in (" ", "\t"):
            r += 1
          if r >= line_end:
            return False
          p += 1
          continue
        if ch in ("(", "[", "{"):
          depth += 1
        elif ch in (")", "]", "}"):
          if depth > 0:
            depth -= 1
          elif (
              allow_same_line
              and ch in ("]", "}")
              and _is_outer_json_after_brace(text, p + 1, is_escaped=False)
          ):
            return False
        elif allow_same_line and depth == 0 and ch == ",":
          if _is_json_comma_member_sep(text, p, is_escaped_dq=False):
            return False
      p += 1
    if line_end < n and text[line_end] in ("\r", "\n"):
      found_close, reached_eof = _has_plain_json_string_continuation_close(
          text, line_end, quote_char=quote_char
      )
      if reached_eof and enclosing_fail_from is not None:
        prev = enclosing_fail_from.get(key)
        if prev is None or line_end < prev:
          enclosing_fail_from[key] = line_end
      return found_close
    if not saw_alt_q and enclosing_fail_from is not None:
      prev = enclosing_fail_from.get(key)
      if prev is None or line1_start < prev:
        enclosing_fail_from[key] = line1_start
    return False
  if lead_bs <= 0:
    return False
  close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
  nl_bs = max(1, low_zero // 2)
  p = val_start
  bs_at_val = 0
  while val_start + bs_at_val < n and text[val_start + bs_at_val] == "\\":
    bs_at_val += 1
  if (
      bs_at_val > 0
      and val_start + bs_at_val < n
      and text[val_start + bs_at_val] == quote_char
      and bs_at_val % period == close_mod
  ):
    if quote_char == '"':
      v_end, _, _ = _scan_same_line_escaped_dq_end(
          text, val_start + bs_at_val - 1, lead_bs=lead_bs
      )
    else:
      v_end = _scan_same_line_escaped_sq_end(
          text,
          val_start + bs_at_val + 1,
          close_mod=close_mod,
          period=period,
          low_zero=low_zero,
          nl_bs=nl_bs,
      )
    if v_end is not None:
      r = val_start + bs_at_val + 1
      while r < n and text[r] in (" ", "\t"):
        r += 1
      if allow_same_line and r < n and text[r] in (",", "}", "]"):
        return True
      p = v_end
      while p < n and text[p] in (" ", "\t"):
        p += 1
      if p >= n:
        return False
      if text[p] in ("}", "]"):
        if allow_same_line and _is_outer_json_after_brace(
            text, p + 1, is_escaped=True, nl_bs=nl_bs
        ):
          return False
        p += 1
      else:
        is_eol_after = text[p] in ("\r", "\n")
        if not is_eol_after and text[p] == "\\":
          bs_after = 0
          while p + bs_after < n and text[p + bs_after] == "\\":
            bs_after += 1
          if (
              (bs_after == 1 or bs_after == nl_bs)
              and p + bs_after < n
              and text[p + bs_after] in ("n", "r")
          ):
            is_eol_after = True
        if not is_eol_after:
          if text[p] == ",":
            if allow_same_line and _is_json_comma_member_sep(
                text, p, is_escaped_dq=True, nl_bs=nl_bs
            ):
              return False
            p += 1
          else:
            p = v_end
    else:
      after_q = val_start + bs_at_val + 1
      if allow_same_line and _is_escaped_json_close_tail(
          text, after_q, n, nl_bs=nl_bs
      ):
        return True
      p = after_q
  line1_start = p
  on_first_line = True
  in_alt_q = False
  saw_alt_q = False
  depth = 0
  while p < n:
    ch = text[p]
    if ch in ("\r", "\n"):
      p += 1
      on_first_line = False
      break
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if p + bs < n and text[p + bs] == quote_char:
        if bs % period == close_mod or ((bs + 1) & -(bs + 1)) < low_zero:
          close_end = p + bs + 1
          if allow_same_line:
            return _is_escaped_json_close_tail(text, close_end, n, nl_bs=nl_bs)
          r = close_end
          r_limit = min(n, close_end + 256)
          while r < r_limit and text[r] in (" ", "\t"):
            r += 1
          if r >= n:
            return False
          p = close_end
          continue
        p += bs + 1
        continue
      if (bs == 1 or bs == nl_bs) and p + bs < n and text[p + bs] in ("n", "r"):
        p += bs + 1
        on_first_line = False
        break
      p += bs if bs % 2 == 0 else bs + 1
      continue
    if ch == quote_char:
      close_end = p + 1
      if allow_same_line:
        return _is_escaped_json_close_tail(text, close_end, n, nl_bs=nl_bs)
      r = close_end
      r_limit = min(n, close_end + 256)
      while r < r_limit and text[r] in (" ", "\t"):
        r += 1
      if r >= n:
        return False
      p = close_end
      continue
    if ch == alt_q:
      in_alt_q = not in_alt_q
      saw_alt_q = True
      p += 1
      continue
    if not in_alt_q:
      if ch in ("(", "[", "{"):
        depth += 1
      elif ch in (")", "]", "}"):
        if depth > 0:
          depth -= 1
        elif (
            allow_same_line
            and ch in ("]", "}")
            and _is_outer_json_after_brace(
                text, p + 1, is_escaped=True, nl_bs=nl_bs
            )
        ):
          return False
      elif allow_same_line and depth == 0 and ch == ",":
        if _is_json_comma_member_sep(text, p, is_escaped_dq=True, nl_bs=nl_bs):
          return False
    p += 1
  if on_first_line:
    if not saw_alt_q and enclosing_fail_from is not None:
      prev = enclosing_fail_from.get(key)
      if prev is None or line1_start < prev:
        enclosing_fail_from[key] = line1_start
    return False
  cont_start = p
  cont_memo = _ENCLOSING_CONT_MEMO.get()
  esc_visited: list[tuple[int, bool]] = []
  at_line_start = True
  seen_sensitive_hdr = False

  def _finish_esc_cont(ans: bool, eof: bool = False) -> bool:
    if cont_memo is not None:
      for l_pos, l_hdr in esc_visited:
        cont_memo[(True, low_zero, quote_char, l_pos, l_hdr)] = (ans, eof)
    if eof and not ans and enclosing_fail_from is not None:
      prev = enclosing_fail_from.get(key)
      if prev is None or cont_start < prev:
        enclosing_fail_from[key] = cont_start
    return ans

  def _escaped_hdr_quote_closes_at(close_end: int) -> tuple[bool, int, bool]:
    r = close_end
    crossed_nl = False
    while r < n:
      ch_r = text[r]
      if ch_r in (" ", "\t", "\r", "\n"):
        if ch_r in ("\r", "\n"):
          crossed_nl = True
        r += 1
        continue
      if ch_r == "\\":
        bs_r = 0
        while r + bs_r < n and text[r + bs_r] == "\\":
          bs_r += 1
        if (
            (bs_r == 1 or bs_r == nl_bs)
            and r + bs_r < n
            and text[r + bs_r] in ("n", "r", "t")
        ):
          if text[r + bs_r] in ("n", "r"):
            crossed_nl = True
          r += bs_r + 1
          continue
      break
    closes = r < n and (
        (
            text[r] == ","
            and _is_json_comma_member_sep(
                text, r, is_escaped_dq=True, nl_bs=nl_bs
            )
        )
        or (
            text[r] in ("}", "]")
            and _is_outer_json_after_brace(
                text, r + 1, is_escaped=True, nl_bs=nl_bs
            )
        )
    )
    return closes, r, crossed_nl

  while p < n:
    if at_line_start:
      while p < n and text[p] in ("\r", "\n", " ", "\t"):
        p += 1
      if p >= n:
        return _finish_esc_cont(False, not seen_sensitive_hdr)
      ckey = (True, low_zero, quote_char, p, seen_sensitive_hdr)
      if cont_memo is not None and ckey in cont_memo:
        c_ans, c_eof = cont_memo[ckey]
        return _finish_esc_cont(c_ans, c_eof)
      esc_visited.append((p, seen_sensitive_hdr))
      if (
          text[p] in ("}", "]")
          and _is_outer_json_after_brace(
              text, p + 1, is_escaped=True, nl_bs=nl_bs
          )
      ) or (
          text[p] == ","
          and _is_json_comma_member_sep(
              text, p, is_escaped_dq=True, nl_bs=nl_bs
          )
      ):
        return _finish_esc_cont(False, False)
      if text[p] in ('"', "'") and _quote_opens_kv_at(
          text, p, escaped_dq=False, allow_semicolon_key=True
      ):
        return _finish_esc_cont(False, False)
      if text[p] == "\\":
        bs_ls = 0
        while p + bs_ls < n and text[p + bs_ls] == "\\":
          bs_ls += 1
        if (
            bs_ls % 2 == 1
            and p + bs_ls < n
            and text[p + bs_ls] == '"'
            and _quote_opens_kv_at(
                text, p + bs_ls - 1, escaped_dq=True, allow_semicolon_key=True
            )
        ):
          return _finish_esc_cont(False, False)
      seen_sensitive_hdr = seen_sensitive_hdr or _is_sensitive_header_at(
          text, p, allow_mismatched_quote=False
      )
      at_line_start = False
    nl_pos = text.find("\n", p)
    if nl_pos != -1:
      cr_pos = text.find("\r", p, nl_pos)
      seg_end = cr_pos if cr_pos != -1 else nl_pos
    else:
      cr_pos = text.find("\r", p)
      seg_end = cr_pos if cr_pos != -1 else n
    cur = p
    bs_pos = text.find("\\", cur, seg_end)
    q_pos = text.find(quote_char, cur, seg_end)
    while cur < seg_end:
      if bs_pos != -1 and bs_pos < cur:
        bs_pos = text.find("\\", cur, seg_end)
      if q_pos != -1 and q_pos < cur:
        q_pos = text.find(quote_char, cur, seg_end)
      if bs_pos == -1 and q_pos == -1:
        break
      if q_pos != -1 and (bs_pos == -1 or q_pos < bs_pos):
        if not seen_sensitive_hdr:
          return _finish_esc_cont(
              _is_escaped_json_close_tail(text, q_pos + 1, n, nl_bs=nl_bs),
              False,
          )
        closes, next_r, crossed_nl = _escaped_hdr_quote_closes_at(q_pos + 1)
        if closes:
          return _finish_esc_cont(True, False)
        if crossed_nl:
          p = next_r
          at_line_start = True
          break
        if next_r > seg_end:
          break
        cur = next_r
        continue
      bs = 0
      while bs_pos + bs < seg_end and text[bs_pos + bs] == "\\":
        bs += 1
      if bs_pos + bs < seg_end and text[bs_pos + bs] == quote_char:
        if bs % period == close_mod or ((bs + 1) & -(bs + 1)) < low_zero:
          close_end = bs_pos + bs + 1
          if not seen_sensitive_hdr:
            return _finish_esc_cont(
                _is_escaped_json_close_tail(text, close_end, n, nl_bs=nl_bs),
                False,
            )
          closes, next_r, crossed_nl = _escaped_hdr_quote_closes_at(close_end)
          if closes:
            return _finish_esc_cont(True, False)
          if crossed_nl:
            p = next_r
            at_line_start = True
            break
          if next_r > seg_end:
            break
          cur = next_r
          continue
        cur = bs_pos + bs + 1
        continue
      if (
          (bs == 1 or bs == nl_bs)
          and bs_pos + bs < seg_end
          and text[bs_pos + bs] in ("n", "r")
      ):
        p = bs_pos + bs + 1
        at_line_start = True
        break
      cur = min(seg_end, bs_pos + (bs if bs % 2 == 0 else bs + 1))
    if at_line_start:
      continue
    if seg_end >= n:
      return _finish_esc_cont(False, not seen_sensitive_hdr)
    p = seg_end + 1
    at_line_start = True
  return _finish_esc_cont(False, not seen_sensitive_hdr)


def _is_sensitive_header_bare_at(
    text: str, pos: int, *, allow_eq_nl_check: bool = True
) -> bool:
  """Returns True when ``pos`` begins an unquoted bare sensitive KV header."""
  n = len(text)
  if (
      pos >= 2
      and text[pos - 2 : pos] in ("\\t", "\\r", "\\n")
      and _count_backslashes_ending_at(text, pos - 2) % 2 == 0
  ):
    return False
  bare_m = _BARE_KV_RE.match(text, pos)
  if bare_m is not None:
    matched_key, _, _, _, _ = _resolve_bare_or_path_kv(
        text, bare_m, max_nl_hops=0, allow_eq_nl_check=allow_eq_nl_check
    )
    if matched_key is not None:
      return True
  # Check up to 3 leading same-line words (including slash/colon path words)
  # for multi-word headers (e.g. "api key: ...", "request/api key: ...",
  # "request:api key: ...", "aws secret access key: ...").
  word_cursor = pos
  first_word = ""
  for words_before in range(1, 4):
    w_start = word_cursor
    if words_before == 1:
      while (
          word_cursor < n
          and text[word_cursor] in ("/", ".", "-")
          and (word_cursor - w_start) <= 64
      ):
        word_cursor += 1
    if word_cursor >= n or text[word_cursor] not in _WORD_START_CHARS:
      break
    while word_cursor < n and (word_cursor - w_start) <= 64:
      ch = text[word_cursor]
      if ch in _WORD_CHARS or ch in ("/", "."):
        word_cursor += 1
      elif (
          ch == ":"
          and word_cursor + 1 < n
          and text[word_cursor + 1] in _PATH_SEG_START_CHARS
      ):
        word_cursor += 1
      else:
        break
    if (
        (word_cursor - w_start) > 64
        or word_cursor <= w_start
        or text[word_cursor - 1] not in _WORD_CHARS
        or "://" in text[w_start:word_cursor]
        or (word_cursor < n and text[word_cursor] in _WORD_CHARS)
    ):
      break
    if words_before == 1:
      first_word = text[w_start:word_cursor]
    if word_cursor >= n or text[word_cursor] not in (" ", "\t"):
      break
    while word_cursor < n and text[word_cursor] in (" ", "\t"):
      word_cursor += 1
    cand_m = _BARE_KV_RE.match(text, word_cursor)
    if cand_m is not None:
      matched_key, _, next_val_start, _, _ = _resolve_bare_or_path_kv(
          text, cand_m, max_nl_hops=0, allow_eq_nl_check=allow_eq_nl_check
      )
      next_is_container = next_val_start < n and text[next_val_start] in (
          "{",
          "[",
          "(",
      )
      if matched_key is not None and (
          matched_key.count(" ") == words_before
          or (
              words_before == 1
              and (cand_m.group("bare") or "").lower() == "token"
              and is_sensitive_key(
                  f"{first_word} {cand_m.group('bare')}",
                  is_container=next_is_container,
              )
          )
          or (
              words_before == 3
              and matched_key.lower() == "secret access key"
              and (
                  first_word.lower() == "aws"
                  or first_word.lower().endswith(("/aws", ":aws"))
              )
          )
      ):
        return True
  return False


def _is_sensitive_header_at(
    text: str,
    pos: int,
    *,
    allow_mismatched_quote: bool = True,
    is_quoted_parent: bool = False,
    check_enclosing_quote: bool | None = None,
    enclosing_fail_from: dict[tuple[bool, int, str], int] | None = None,
    out_enclosed_match: list[bool] | None = None,
    allow_eq_nl_check: bool = True,
) -> bool:
  """Returns True when ``pos`` begins a sensitive KV header on the next line."""
  n = len(text)
  if pos >= n:
    return False
  if not is_quoted_parent and text[pos] not in ('"', "'", "\\"):
    if allow_eq_nl_check:
      hdr_cache = _UNQUOTED_SENS_HDR_CACHE.get()
      if hdr_cache is not None:
        cached_hit = hdr_cache.get(pos)
        if cached_hit is not None:
          return cached_hit
        res = _is_sensitive_header_bare_at(text, pos, allow_eq_nl_check=True)
        if len(hdr_cache) >= 32768:
          hdr_cache.clear()
        hdr_cache[pos] = res
        return res
    return _is_sensitive_header_bare_at(
        text, pos, allow_eq_nl_check=allow_eq_nl_check
    )
  check_enclosing = (
      is_quoted_parent
      if check_enclosing_quote is None
      else check_enclosing_quote
  )
  lead_bs = 0
  while pos + lead_bs < n and text[pos + lead_bs] == "\\":
    lead_bs += 1
  if (
      lead_bs > 0
      and lead_bs % 2 == 1
      and pos + lead_bs < n
      and text[pos + lead_bs] == '"'
  ):
    edq_start = pos + lead_bs - 1
    end_tok, stop_pos, close_start = _scan_same_line_escaped_dq_end(
        text, edq_start, lead_bs=lead_bs
    )
    inner_end_tok = end_tok
    inner_close_start: int | None = close_start if end_tok is not None else None
    conn_m: re.Match[str] | None = None
    used_mismatched = False
    if end_tok is not None:
      conn_m = _QUOTED_CONN_RE.match(text, end_tok)
      if (
          conn_m is None
          and allow_mismatched_quote
          and _can_try_mismatched_quote_before(
              text,
              text[edq_start + 2 : close_start],
              end_tok,
              end_tok - 2,
              escaped_dq=True,
              allow_error_marker_tail=not is_quoted_parent,
          )
      ):
        found = _scan_mismatched_quote_key_kv(text, edq_start + 2)
        if found is not None:
          _, close_start, conn_m = found
          used_mismatched = True
    elif allow_mismatched_quote:
      closed_on_line = (
          stop_pos < n and text[stop_pos] == '"' and close_start > edq_start + 2
      )
      if closed_on_line:
        inner_end_tok = stop_pos + 1
        inner_close_start = stop_pos
        conn_m = _QUOTED_CONN_RE.match(text, stop_pos + 1)
        if conn_m is not None:
          used_mismatched = True
      if conn_m is None:
        if closed_on_line:
          is_escaped_close = close_start < stop_pos
          raw_end = close_start if is_escaped_close else stop_pos
          can_try_mismatched = _can_try_mismatched_quote_before(
              text,
              text[edq_start + 2 : raw_end],
              stop_pos + 1,
              stop_pos - 1 if is_escaped_close else stop_pos,
              escaped_dq=is_escaped_close,
              allow_error_marker_tail=not is_quoted_parent,
          )
        else:
          can_try_mismatched = True
        if can_try_mismatched:
          found = _scan_mismatched_quote_key_kv(text, edq_start + 2)
          if found is not None:
            _, close_start, conn_m = found
            used_mismatched = True
    if conn_m is None:
      return False
    decoded_key = _decode_escaped_quoted_kv_key(
        text[edq_start + 2 : close_start]
    )
    val_start, _ = _skip_kv_whitespace(text, conn_m.end())
    if used_mismatched:
      if not _is_valid_mismatched_quoted_header_key(decoded_key):
        return False
      if _is_structural_mismatched_lookalike(
          text,
          val_start,
          inner_end_tok=inner_end_tok,
          inner_close_start=inner_close_start,
      ):
        return False
    is_container = val_start < n and text[val_start] in ("{", "[", "(")
    if not is_sensitive_key(decoded_key, is_container=is_container):
      return False
    if _is_quoted_header_value_prose(text, conn_m.group(0), val_start):
      return False
    if (
        used_mismatched
        and check_enclosing
        and _is_enclosing_json_string_literal(
            text,
            val_start,
            is_escaped_dq=True,
            lead_bs=lead_bs,
            quote_char='"',
            enclosing_fail_from=enclosing_fail_from,
            allow_same_line=is_quoted_parent,
        )
    ):
      if out_enclosed_match is not None:
        out_enclosed_match.append(True)
      return False
    return True
  if (
      lead_bs > 0
      and lead_bs % 2 == 1
      and pos + lead_bs < n
      and text[pos + lead_bs] == "'"
  ):
    inner_start = pos + lead_bs + 1
    found = _scan_mismatched_quote_key_kv(text, inner_start)
    if found is None:
      return False
    _, close_start, conn_m = found
    is_matched_esq = (
        text[close_start] == "\\" and conn_m.start() - close_start == 2
    )
    if not is_matched_esq and not allow_mismatched_quote:
      return False
    decoded_key = _decode_escaped_quoted_kv_key(text[inner_start:close_start])
    val_start, _ = _skip_kv_whitespace(text, conn_m.end())
    if not is_matched_esq:
      if not _is_valid_mismatched_quoted_header_key(decoded_key):
        return False
      if _is_structural_mismatched_lookalike(text, val_start):
        return False
    is_container = val_start < n and text[val_start] in ("{", "[", "(")
    if not is_sensitive_key(decoded_key, is_container=is_container):
      return False
    if _is_quoted_header_value_prose(text, conn_m.group(0), val_start):
      return False
    if (
        not is_matched_esq
        and check_enclosing
        and _is_enclosing_json_string_literal(
            text,
            val_start,
            is_escaped_dq=True,
            lead_bs=lead_bs,
            quote_char="'",
            enclosing_fail_from=enclosing_fail_from,
            allow_same_line=is_quoted_parent,
        )
    ):
      if out_enclosed_match is not None:
        out_enclosed_match.append(True)
      return False
    return True
  if text[pos] in ('"', "'"):
    ch = text[pos]
    end_tok = _scan_same_line_quote_end(text, pos)
    conn_m = (
        _QUOTED_CONN_RE.match(text, end_tok) if end_tok is not None else None
    )
    used_mismatched = False
    if conn_m is not None:
      decoded_key = (
          _decode_quoted_kv_key(text[pos:end_tok])
          if ch == '"'
          else text[pos + 1 : end_tok - 1]
      )
    elif allow_mismatched_quote and (
        end_tok is None
        or _can_try_mismatched_quote_before(
            text,
            text[pos + 1 : end_tok - 1],
            end_tok,
            end_tok - 1,
            escaped_dq=False,
            allow_error_marker_tail=not is_quoted_parent,
        )
    ):
      found = _scan_mismatched_quote_key_kv(text, pos + 1)
      if found is None:
        return False
      _, close_start, conn_m = found
      raw_inner = text[pos + 1 : close_start]
      decoded_key = (
          _decode_quoted_kv_key(f'"{raw_inner}"') if ch == '"' else raw_inner
      )
      used_mismatched = True
    else:
      return False
    val_start, _ = _skip_kv_whitespace(text, conn_m.end())
    if used_mismatched:
      if not _is_valid_mismatched_quoted_header_key(decoded_key):
        return False
      if _is_structural_mismatched_lookalike(
          text,
          val_start,
          inner_end_tok=end_tok,
          inner_close_start=end_tok - 1 if end_tok is not None else None,
      ):
        return False
    is_container = val_start < n and text[val_start] in ("{", "[", "(")
    if not is_sensitive_key(decoded_key, is_container=is_container):
      return False
    if _is_quoted_header_value_prose(text, conn_m.group(0), val_start):
      return False
    if (
        used_mismatched
        and check_enclosing
        and _is_enclosing_json_string_literal(
            text,
            val_start,
            is_escaped_dq=False,
            quote_char=ch,
            enclosing_fail_from=enclosing_fail_from,
            allow_same_line=is_quoted_parent,
        )
    ):
      if out_enclosed_match is not None:
        out_enclosed_match.append(True)
      return False
    return True
  return _is_sensitive_header_bare_at(text, pos)


def _strip_matching_quotes(raw_val: str) -> str:
  """Strips matching outer quotes (or escaped quotes) from a scalar string."""
  n = len(raw_val)
  if n >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ('"', "'"):
    return raw_val[1:-1]
  if n >= 4 and raw_val[0] == "\\" and raw_val[-1] in ('"', "'"):
    q = raw_val[-1]
    lead_bs = 0
    while lead_bs < n and raw_val[lead_bs] == "\\":
      lead_bs += 1
    if (
        lead_bs % 2 == 1
        and lead_bs < n
        and raw_val[lead_bs] == q
        and n >= 2 * (lead_bs + 1)
    ):
      delim = "\\" * lead_bs + q
      if raw_val.endswith(delim):
        trail_start = n - (lead_bs + 1)
        if trail_start == lead_bs + 1 or raw_val[trail_start - 1] != "\\":
          return raw_val[lead_bs + 1 : trail_start]
  return raw_val


def _skip_kv_whitespace(text: str, pos: int) -> tuple[int, int]:
  """Advances past whitespace and JSON \\t/\\r/\\n escapes after a KV connector.

  Returns ``(new_pos, newline_count)`` counting both literal ``\\n`` and
  JSON-escaped ``\\\\n`` line breaks.
  """
  n = len(text)
  newlines = 0
  while pos < n:
    ch = text[pos]
    if ch.isspace():
      if ch == "\n":
        newlines += 1
      pos += 1
    elif ch == "\\":
      bs = 0
      while pos + bs < n and text[pos + bs] == "\\":
        bs += 1
      if pos + bs < n and text[pos + bs] in ("t", "r", "n"):
        after_esc = pos + bs + 1
        if bs % 2 == 1 or (
            after_esc < n
            and (
                text[after_esc].isspace()
                or (
                    text[after_esc] == "\\"
                    and after_esc + 1 < n
                    and text[after_esc + 1] in ("t", "r", "n", "\\")
                )
            )
        ):
          if text[pos + bs] == "n":
            newlines += 1
          pos = after_esc
          continue
      break
    else:
      break
  return pos, newlines


def _starts_cookie_eq_pair(text: str, pos: int) -> bool:
  """Returns True when ``pos`` begins a ``<valid_cookie_name>=`` pair."""
  n = len(text)
  k = pos
  while k < n:
    m = _COOKIE_NAME_SCAN_RE.match(text, k)
    if m is not None:
      k = m.end()
      if k >= n:
        break
    if text[k] != "\\":
      break
    bs = 0
    while k + bs < n and text[k + bs] == "\\":
      bs += 1
    if k + bs < n and text[k + bs] in ("t", "r", "n") and bs % 2 == 1:
      return False
    k += bs
  return k > pos and k < n and text[k] == "="


_COOKIE_DIAG_KEYS = frozenset(
    {
        "status",
        "reason",
        "result",
        "state",
        "error",
        "err",
        "code",
        "error_code",
        "status_code",
        "msg",
        "message",
        "detail",
    }
)
_SET_COOKIE_EXT_FLAG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def _scan_cookie_diag_kv_end(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> int | None:
  """Returns end offset when ``pos`` begins a safe diagnostic ``key=val``."""
  n = len(text)
  k = pos
  while k < n:
    m = _COOKIE_NAME_SCAN_RE.match(text, k)
    if m is not None:
      k = m.end()
      if k >= n:
        break
    if text[k] != "\\":
      break
    bs = 0
    while k + bs < n and text[k + bs] == "\\":
      bs += 1
    if k + bs < n and text[k + bs] in ("t", "r", "n") and bs % 2 == 1:
      break
    k += bs
  if k <= pos:
    return None
  eq_p = _skip_cookie_hws(text, k, in_escaped_json=in_escaped_json)
  if eq_p >= n or text[eq_p] != "=":
    return None
  pair_name = text[pos:k]
  if is_sensitive_key(pair_name, is_container=False):
    return None
  norm_name = _normalize_key_name(pair_name)
  if (
      norm_name not in _SAFE_DIAGNOSTIC_SCALAR_KEYS
      and norm_name not in _COOKIE_DIAG_KEYS
  ):
    return None
  val_start = _skip_cookie_hws(text, eq_p + 1, in_escaped_json=in_escaped_json)
  if val_start >= n:
    return None
  if text[val_start] in ('"', "'"):
    q = text[val_start]
    val_end = val_start + 1
    while val_end < n and text[val_end] != q and text[val_end] not in "\r\n":
      val_end += 1
    if val_end >= n or text[val_end] != q:
      return None
    unq_tok = text[val_start + 1 : val_end]
    val_end += 1
  else:
    val_end = val_start
    while (
        val_end < n
        and not text[val_end].isspace()
        and text[val_end] not in ",;)}]\"'\r\n"
    ):
      if text[val_end] == "\\":
        bs = 0
        while val_end + bs < n and text[val_end + bs] == "\\":
          bs += 1
        if (
            val_end + bs < n
            and text[val_end + bs] in ("t", "r", "n", '"', "'")
            and bs % 2 == 1
        ):
          val_end += bs - 1
          break
        val_end += bs
      else:
        val_end += 1
    unq_tok = text[val_start:val_end]
  if not unq_tok:
    return None
  if _CRITICAL_ERROR_MARKERS_RE.fullmatch(unq_tok) is not None or (
      norm_name in _COOKIE_DIAG_KEYS
      and (
          unq_tok.lower() in _SAFE_AUTH_STATUS_VALUES
          or (
              unq_tok.isascii()
              and unq_tok.isdigit()
              and len(unq_tok) == 3
              and 100 <= int(unq_tok) <= 599
          )
          or _is_safe_cookie_diag_error_code(unq_tok)
      )
  ):
    return val_end
  return None


_COOKIE_DIAG_NON_EQ_PREFIX_LABELS = _SAFE_ERROR_LINE_PREFIX_LABELS | frozenset(
    {"failed"}
)


def _scan_cookie_diag_non_eq_end(
    text: str, pair_name: str, end_pos: int
) -> int | None:
  """Returns end offset when ``pair_name`` at ``end_pos`` is a diagnostic."""
  n = len(text)
  if _CRITICAL_ERROR_MARKERS_RE.fullmatch(pair_name) is not None and not (
      end_pos < n
      and (
          text[end_pos] == ":"
          or _COOKIE_KV_CONN_RE.match(text, end_pos) is not None
      )
  ):
    return end_pos
  if pair_name.lower() in _COOKIE_DIAG_NON_EQ_PREFIX_LABELS:
    conn = end_pos
    while conn < n and text[conn] in (" ", "\t"):
      conn += 1
    if conn < n and text[conn] in (":", "-"):
      after_conn = conn + 1
      while after_conn < n and text[after_conn] in (" ", "\t"):
        after_conn += 1
      err_m = _CRITICAL_ERROR_MARKERS_RE.match(text, after_conn)
      if err_m is not None and (
          err_m.end() >= n
          or not (
              text[err_m.end()].isalnum() or text[err_m.end()] in ("_", "=")
          )
      ):
        return err_m.end()
  return None


def _scan_cookie_bare_token(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> int:
  """Scans a bare cookie token name and returns its end offset."""
  n = len(text)
  k = pos
  while k < n:
    m = _COOKIE_NAME_SCAN_RE.match(text, k)
    if m is not None:
      k = m.end()
      if k >= n:
        break
    if text[k] != "\\":
      break
    probe_bs = _skip_cookie_benign_bs_runs(
        text, k, in_escaped_json=in_escaped_json
    )
    if probe_bs > k and (
        (probe_bs < n and text[probe_bs] in (",", ";"))
        or _is_cookie_header_end(
            text, probe_bs, in_escaped_json=in_escaped_json
        )
    ):
      break
    bs = 0
    while k + bs < n and text[k + bs] == "\\":
      bs += 1
    if (
        k + bs < n
        and (
            text[k + bs] in ("t", "r", "n")
            or (in_escaped_json and text[k + bs] == '"')
        )
        and bs % 2 == 1
    ):
      k += bs - 1
      break
    k += bs
  return k


def _odd_escaped_dq_lead_bs(text: str, pos: int) -> int:
  """Returns odd leading backslash count before an escaped quote, else 0."""
  n = len(text)
  bs = 0
  while pos + bs < n and text[pos + bs] == "\\":
    bs += 1
  if bs > 0 and bs % 2 == 1 and pos + bs < n and text[pos + bs] == '"':
    return bs
  return 0


def _starts_cookie_diag_non_eq_at(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``pos`` begins a bare or label-prefixed error marker."""
  n = len(text)
  k = _scan_cookie_bare_token(text, pos, in_escaped_json=in_escaped_json)
  if k <= pos or (k < n and text[k] == "="):
    return False
  return _scan_cookie_diag_non_eq_end(text, text[pos:k], k) is not None


def _is_cookie_apostrophe(
    text: str,
    pos: int,
    start: int,
    limit: int,
    *,
    closing: bool = False,
) -> bool:
  """Returns True when ``'`` at ``pos`` is an English apostrophe."""
  if pos <= start or pos + 1 >= limit:
    return False
  prev1 = text[pos - 1]
  nxt1 = text[pos + 1]
  if (
      not closing
      and nxt1 in (" ", "\t")
      and prev1 in ("s", "S")
      and pos >= start + 2
      and text[pos - 2].isalpha()
  ):
    return True
  if not nxt1.isalpha() or not prev1.isalpha():
    return False
  if pos >= start + 2 and text[pos - 2].isalpha():
    return text[pos - 2 : pos].lower() not in ("br", "rb", "fr", "rf") or (
        pos >= start + 3 and text[pos - 3].isalpha()
    )
  if prev1 in ("I", "i"):
    return (
        pos + 3 <= limit
        and text[pos + 1 : pos + 3].lower() in ("ve", "ll")
        and (pos + 3 >= limit or not text[pos + 3].isalpha())
    ) or (
        nxt1.lower() in ("m", "d")
        and (pos + 2 >= limit or not text[pos + 2].isalpha())
    )
  if prev1 in ("o", "O"):
    return (
        pos + 6 <= limit
        and text[pos + 1 : pos + 6].lower() == "clock"
        and (pos + 6 >= limit or not text[pos + 6].isalpha())
    )
  return False


def _can_open_cookie_quote_at(text: str, cur: int, start: int) -> bool:
  """Returns True when a bare quote at ``cur`` is not mid-word."""
  if cur <= start:
    return True
  prev = text[cur - 1]
  if prev in (" ", "\t", "{", "[", "(", ",", ":", "=", ";"):
    return True
  prefix_seps = (" ", "\t", "{", "[", "(", ",", ":")
  if prev.lower() in ("b", "r", "u", "f"):
    if cur - 1 == start or text[cur - 2] in prefix_seps:
      return True
  if cur - 2 >= start and text[cur - 2 : cur].lower() in (
      "rb",
      "br",
      "fr",
      "rf",
  ):
    if cur - 2 == start or text[cur - 3] in prefix_seps:
      return True
  return False


def _scan_cookie_line_quote_limits(
    text: str,
    start: int,
    end: int,
    *,
    esc_quote_mode: bool = False,
) -> tuple[int, int, int, int]:
  """Scans a cookie line for effective end and rightmost closing quote indices."""
  last_edq = -1
  last_close_dq = -1
  last_close_sq = -1
  cur = start
  while cur < end:
    ch = text[cur]
    if ch in ("\n", "\r"):
      break
    if ch == "\\":
      bs = 1
      while cur + bs < end and text[cur + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and cur + bs < end and text[cur + bs] in ("n", "r"):
        break
      if bs == 1 and cur + 1 < end and text[cur + 1] == '"':
        last_edq = cur + 1
        cur += 2
        continue
      if bs % 2 == 1 and cur + bs < end and text[cur + bs] in ("'", '"'):
        cur += bs + 1
        continue
      cur += bs
      continue
    if ch == '"':
      if esc_quote_mode:
        break
      last_close_dq = cur
    elif ch == "'" and not _is_cookie_apostrophe(
        text, cur, start, end, closing=True
    ):
      last_close_sq = cur
    cur += 1
  return cur, last_edq, last_close_dq, last_close_sq


def _step_cookie_line_quote(
    text: str,
    cur: int,
    start: int,
    limit: int,
    quote_char: str | None,
    *,
    esc_quote_mode: bool,
    last_edq: int,
    last_close_dq: int,
    last_close_sq: int,
    skip_escaped_parens: bool = False,
) -> tuple[int, str | None, bool, bool]:
  """Advances one quote or escape step on a single cookie line.

  Returns ``(next_cur, next_quote_char, consumed, stop)``.
  """
  ch = text[cur]
  if quote_char is None:
    if ch in ("\n", "\r"):
      return cur, None, True, True
    if ch == "\\":
      bs = 1
      while cur + bs < limit and text[cur + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and cur + bs < limit and text[cur + bs] in ("n", "r"):
        return cur, None, True, True
      if (
          bs == 1
          and cur + 1 < limit
          and text[cur + 1] == '"'
          and (esc_quote_mode or _can_open_cookie_quote_at(text, cur, start))
      ):
        next_q = '\\"' if cur + 1 < last_edq else None
        return cur + 2, next_q, True, False
      if bs % 2 == 1 and cur + bs < limit:
        nxt = text[cur + bs]
        if nxt in ("'", '"') or (skip_escaped_parens and nxt in ("(", ")")):
          return cur + bs + 1, None, True, False
      return cur + bs, None, True, False
    if esc_quote_mode and ch == '"':
      return cur, None, True, True
    if ch == '"':
      next_q = (
          '"'
          if cur < last_close_dq and _can_open_cookie_quote_at(text, cur, start)
          else None
      )
      return cur + 1, next_q, True, False
    if ch == "'":
      next_q = (
          "'"
          if cur < last_close_sq
          and _can_open_cookie_quote_at(text, cur, start)
          and not _is_cookie_apostrophe(text, cur, start, limit, closing=False)
          else None
      )
      return cur + 1, next_q, True, False
    return cur, None, False, False

  if ch in ("\n", "\r") or (esc_quote_mode and ch == '"'):
    return cur, quote_char, True, True
  if ch == "\\":
    bs = 1
    while cur + bs < limit and text[cur + bs] == "\\":
      bs += 1
    if bs % 2 == 1 and cur + bs < limit and text[cur + bs] in ("n", "r"):
      return cur, quote_char, True, True
    if quote_char == '\\"':
      if bs == 1 and cur + 1 < limit and text[cur + 1] == '"':
        return cur + 2, None, True, False
      if bs % 2 == 1 and cur + bs < limit and text[cur + bs] == '"':
        return cur + bs + 1, quote_char, True, False
      return cur + bs, quote_char, True, False
    if bs % 2 == 1 and cur + bs < limit:
      return cur + bs + 1, quote_char, True, False
    return cur + bs, quote_char, True, False
  if quote_char == '"' and ch == '"':
    return cur + 1, None, True, False
  if (
      quote_char == "'"
      and ch == "'"
      and not _is_cookie_apostrophe(text, cur, start, limit, closing=True)
  ):
    return cur + 1, None, True, False
  return cur + 1, quote_char, True, False


def _build_cookie_line_container_map(
    text: str,
    start: int,
    end: int,
    *,
    esc_quote_mode: bool = False,
    max_len: int = 65536,
    max_depth: int = 8,
) -> dict[int, int]:
  """Precomputes balanced container end offsets on a single line in O(N)."""
  pairs = {"{": "}", "[": "]", "(": ")"}
  closers = {"}", "]", ")"}
  eff_end, last_edq, last_close_dq, last_close_sq = (
      _scan_cookie_line_quote_limits(
          text, start, end, esc_quote_mode=esc_quote_mode
      )
  )
  stack: list[tuple[int, str, int]] = []
  counts = {"}": 0, "]": 0, ")": 0}
  quote_char: str | None = None
  close_map: dict[int, int] = {}
  cur = start
  while cur < eff_end:
    next_cur, next_quote, consumed, stop = _step_cookie_line_quote(
        text,
        cur,
        start,
        eff_end,
        quote_char,
        esc_quote_mode=esc_quote_mode,
        last_edq=last_edq,
        last_close_dq=last_close_dq,
        last_close_sq=last_close_sq,
    )
    if stop:
      break
    if consumed:
      cur = next_cur
      quote_char = next_quote
      continue
    ch = text[cur]
    if ch in pairs:
      exp = pairs[ch]
      stack.append((cur, exp, 1))
      counts[exp] += 1
    elif ch in closers and counts[ch] > 0:
      dropped_depth = 0
      while stack:
        open_pos, exp_close, sub_depth = stack.pop()
        counts[exp_close] -= 1
        if exp_close == ch:
          eff_depth = (
              max(sub_depth, dropped_depth + 1)
              if dropped_depth > 0
              else sub_depth
          )
          if eff_depth <= max_depth and cur + 1 - open_pos <= max_len:
            close_map[open_pos] = cur + 1
          if stack:
            p_open, p_exp, p_depth = stack[-1]
            if eff_depth + 1 > p_depth:
              stack[-1] = (p_open, p_exp, eff_depth + 1)
          break
        if sub_depth > dropped_depth:
          dropped_depth = sub_depth
    cur += 1
  return close_map


def _build_cookie_paren_balance(
    text: str,
    start: int,
    end: int,
    *,
    esc_quote_mode: bool = False,
) -> tuple[list[int], list[int]]:
  """Computes prefix paren balance and suffix minima over a cookie line."""
  eff_end, last_edq, last_close_dq, last_close_sq = (
      _scan_cookie_line_quote_limits(
          text, start, end, esc_quote_mode=esc_quote_mode
      )
  )
  span = max(0, eff_end - start)
  prefix = [0] * (span + 1)
  bal = 0
  quote_char: str | None = None
  cur = start
  while cur < eff_end:
    next_cur, next_quote, consumed, stop = _step_cookie_line_quote(
        text,
        cur,
        start,
        eff_end,
        quote_char,
        esc_quote_mode=esc_quote_mode,
        last_edq=last_edq,
        last_close_dq=last_close_dq,
        last_close_sq=last_close_sq,
        skip_escaped_parens=True,
    )
    if stop:
      for fill_pos in range(cur + 1, eff_end + 1):
        prefix[fill_pos - start] = bal
      break
    if consumed:
      for fill_pos in range(cur + 1, next_cur + 1):
        prefix[fill_pos - start] = bal
      cur = next_cur
      quote_char = next_quote
      continue
    ch = text[cur]
    if ch == "(":
      bal += 1
    elif ch == ")":
      bal -= 1
    prefix[cur - start + 1] = bal
    cur += 1
  suffix_min = [0] * (span + 1)
  suffix_min[span] = prefix[span]
  for idx in range(span - 1, -1, -1):
    val = prefix[idx]
    nxt_min = suffix_min[idx + 1]
    suffix_min[idx] = val if val < nxt_min else nxt_min
  return prefix, suffix_min


def _is_local_edq_cookie_container(raw_cont: str) -> bool:
  """Returns True when a container uses balanced escaped double quotes only."""
  if '\\"' not in raw_cont:
    return False
  n = len(raw_cont)
  i = 0
  saw_edq = False
  in_edq = False
  in_sq = False
  while i < n:
    ch = raw_cont[i]
    if ch == "\\":
      bs = 0
      while i + bs < n and raw_cont[i + bs] == "\\":
        bs += 1
      nxt = raw_cont[i + bs] if i + bs < n else ""
      if nxt == '"':
        if not in_sq:
          if bs % 2 == 0:
            return False
          if bs == 1:
            if in_edq:
              in_edq = False
              saw_edq = True
            elif _can_open_cookie_quote_at(raw_cont, i, 0):
              in_edq = True
        i += bs + 1
        continue
      if nxt == "'" and bs % 2 == 1:
        i += bs + 1
        continue
      i += bs
      continue
    if in_sq:
      if ch == "'" and not _is_cookie_apostrophe(
          raw_cont, i, 0, n, closing=True
      ):
        in_sq = False
    elif in_edq:
      if ch == '"':
        return False
    else:
      if ch == '"':
        return False
      if ch == "'" and not _is_cookie_apostrophe(
          raw_cont, i, 0, n, closing=False
      ):
        in_sq = True
    i += 1
  return saw_edq and not in_edq


CookieEdqMemo = dict[tuple[bool, int], list[tuple[int, int, int]]]


def _compute_cookie_line_last_edq(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    edq_memo: CookieEdqMemo | None = None,
) -> int:
  """Returns the last escaped double-quote offset on the current line."""
  n = len(text)
  if pos >= n:
    return -1
  anchor = pos
  while anchor > 0 and text[anchor - 1] == "\\":
    anchor -= 1
  nl = text.find("\n", pos)
  cr = text.find("\r", pos)
  line_end = n
  if nl != -1 and nl < line_end:
    line_end = nl
  if cr != -1 and cr < line_end:
    line_end = cr
  if edq_memo is not None:
    key = (in_escaped_json, line_end)
    spans = edq_memo.get(key)
    next_span_idx = -1
    if spans:
      last_s0, last_eff, last_cached_edq = spans[-1]
      if last_s0 <= anchor <= last_eff:
        if last_cached_edq == -1 or anchor > last_cached_edq:
          return -1
        return last_cached_edq if last_cached_edq > pos else -1
      if anchor < last_s0:
        idx = bisect.bisect_right(spans, (anchor, n + 1, n + 1))
        if idx > 0:
          _, eff_end, cached_edq = spans[idx - 1]
          if anchor <= eff_end:
            if cached_edq == -1 or anchor > cached_edq:
              return -1
            return cached_edq if cached_edq > pos else -1
        if idx < len(spans):
          next_span_idx = idx
    scan_limit = (
        spans[next_span_idx][0]
        if spans is not None and next_span_idx >= 0
        else line_end
    )
    if in_escaped_json:
      if (dq := text.find('"', anchor, scan_limit)) != -1:
        if dq > anchor and text.find("\\", anchor, dq) == -1:
          if spans is None:
            edq_memo[key] = [(anchor, dq, -1)]
          elif next_span_idx >= 0:
            spans.insert(next_span_idx, (anchor, dq, -1))
          else:
            spans.append((anchor, dq, -1))
          return -1
      elif text.find("\\", anchor, scan_limit) == -1:
        if spans is not None and next_span_idx >= 0:
          ns0, ne0, nedq = spans[next_span_idx]
          if not (ns0 < line_end and text[ns0] == '"'):
            spans[next_span_idx] = (anchor, ne0, nedq)
            return nedq if nedq > pos else -1
          spans.insert(next_span_idx, (anchor, ns0, -1))
          return -1
        if spans is None:
          edq_memo[key] = [(anchor, line_end, -1)]
        else:
          spans.append((anchor, line_end, -1))
        return -1
    elif (
        text.find('\\"', anchor, scan_limit) == -1
        and text.find("\\", anchor, scan_limit) == -1
    ):
      if spans is not None and next_span_idx >= 0:
        ns0, ne0, nedq = spans[next_span_idx]
        spans[next_span_idx] = (anchor, ne0, nedq)
        return nedq if nedq > pos else -1
      if spans is None:
        edq_memo[key] = [(anchor, line_end, -1)]
      else:
        spans.append((anchor, line_end, -1))
      return -1
    eff_end, last_edq, _, _ = _scan_cookie_line_quote_limits(
        text, anchor, scan_limit, esc_quote_mode=in_escaped_json
    )
    if spans is not None and next_span_idx >= 0:
      ns0, ne0, nedq = spans[next_span_idx]
      if (
          eff_end == scan_limit
          and eff_end == ns0
          and not (
              in_escaped_json and eff_end < line_end and text[eff_end] == '"'
          )
      ):
        comb_edq = nedq if nedq >= 0 else last_edq
        spans[next_span_idx] = (anchor, ne0, comb_edq)
        return comb_edq if comb_edq > pos else -1
      spans.insert(next_span_idx, (anchor, eff_end, last_edq))
    elif spans is None:
      edq_memo[key] = [(anchor, eff_end, last_edq)]
    else:
      spans.append((anchor, eff_end, last_edq))
    return last_edq if last_edq > pos else -1
  if text.find('\\"', anchor, line_end) == -1:
    return -1
  last_edq = _scan_cookie_line_quote_limits(
      text, anchor, line_end, esc_quote_mode=in_escaped_json
  )[1]
  return last_edq if last_edq > pos else -1


def _find_cookie_diag_container_end(
    text: str,
    start: int,
    *,
    max_len: int = 1024,
    max_depth: int = 8,
    esc_quote_mode: bool = False,
    failed_budget: list[int] | None = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
) -> tuple[int | None, int, bool]:
  """Finds balanced ``{}``/``[]``/``()`` end in Cookie text."""
  pairs = {"{": "}", "[": "]", "(": ")"}
  if start >= len(text) or text[start] not in pairs:
    return (None, start, esc_quote_mode)
  if failed_budget is not None:
    if failed_budget[0] <= 0:
      return (None, start, esc_quote_mode)
    max_len = min(max_len, failed_budget[0] + 1)

  def _fail(stop_p: int, eq_mode: bool) -> tuple[None, int, bool]:
    if failed_budget is not None:
      failed_budget[0] = max(0, failed_budget[0] - max(1, stop_p - start))
    return (None, stop_p, eq_mode)

  limit = min(len(text), start + max_len)
  stack: list[str] = [pairs[text[start]]]
  pos = start + 1
  quote_char: str | None = None
  used_local_edq = False
  saw_bare_dq = False
  local_last_edq: int | None = line_last_edq
  while pos < limit:
    ch = text[pos]
    if ch in ("\r", "\n"):
      return _fail(pos, esc_quote_mode)
    if quote_char is None:
      if ch == "\\":
        bs = 0
        while pos + bs < limit and text[pos + bs] == "\\":
          bs += 1
        if pos + bs < limit and text[pos + bs] in ("n", "r") and bs % 2 == 1:
          return _fail(pos + bs - 1, esc_quote_mode)
        if pos + bs < limit and text[pos + bs] == '"':
          if esc_quote_mode and bs == 1:
            quote_char = '\\"'
            pos += 2
            continue
          if (
              not esc_quote_mode
              and bs == 1
              and _can_open_cookie_quote_at(text, pos, start)
          ):
            if local_last_edq is None:
              if edq_memo is not None:
                local_last_edq = _compute_cookie_line_last_edq(
                    text,
                    pos,
                    in_escaped_json=esc_quote_mode,
                    edq_memo=edq_memo,
                )
              else:
                scan_p = pos
                last_p = -1
                while scan_p < limit:
                  sch = text[scan_p]
                  if sch in ("\r", "\n"):
                    break
                  if sch == "\\":
                    sbs = 1
                    while scan_p + sbs < limit and text[scan_p + sbs] == "\\":
                      sbs += 1
                    if (
                        sbs % 2 == 1
                        and scan_p + sbs < limit
                        and text[scan_p + sbs] in ("n", "r")
                    ):
                      break
                    if (
                        sbs == 1
                        and scan_p + 1 < limit
                        and text[scan_p + 1] == '"'
                    ):
                      last_p = scan_p + 1
                      scan_p += 2
                      continue
                    if (
                        sbs % 2 == 1
                        and scan_p + sbs < limit
                        and text[scan_p + sbs] in ("'", '"')
                    ):
                      scan_p += sbs + 1
                      continue
                    scan_p += sbs
                    continue
                  scan_p += 1
                local_last_edq = last_p
            if pos + 1 < local_last_edq:
              quote_char = '\\"'
              used_local_edq = True
              pos += 2
              continue
          if bs % 2 == 1:
            if esc_quote_mode:
              return _fail(pos, esc_quote_mode)
            pos += bs + 1
            continue
        if bs % 2 == 1 and pos + bs < limit and text[pos + bs] == "'":
          pos += bs + 1
          continue
        pos += bs
        continue
      if ch == '"':
        if esc_quote_mode:
          return _fail(pos, True)
        saw_bare_dq = True
        quote_char = '"'
        pos += 1
        continue
      if ch == "'":
        if not _is_cookie_apostrophe(text, pos, start, limit, closing=False):
          quote_char = "'"
        pos += 1
        continue
      if ch in pairs:
        stack.append(pairs[ch])
        if len(stack) > max_depth:
          return _fail(pos + 1, esc_quote_mode)
      elif ch in ("}", "]", ")"):
        if not stack or stack[-1] != ch:
          return _fail(pos + 1, esc_quote_mode)
        stack.pop()
        if not stack:
          return (
              pos + 1,
              pos + 1,
              esc_quote_mode or (used_local_edq and not saw_bare_dq),
          )
      pos += 1
    elif quote_char == '\\"':
      if ch == '"':
        if esc_quote_mode:
          return _fail(pos, True)
        saw_bare_dq = True
        pos += 1
        continue
      if ch == "\\":
        bs = 0
        while pos + bs < limit and text[pos + bs] == "\\":
          bs += 1
        if pos + bs < limit and text[pos + bs] in ("n", "r") and bs % 2 == 1:
          return _fail(pos + bs - 1, esc_quote_mode)
        if pos + bs < limit and text[pos + bs] == '"':
          if bs == 1:
            quote_char = None
            pos += 2
            continue
          if esc_quote_mode:
            return _fail(pos, True)
          pos += bs + 1
          continue
        pos += bs
        continue
      pos += 1
    elif esc_quote_mode and quote_char == "'":
      if ch == '"':
        return _fail(pos, True)
      if ch == "\\":
        bs = 0
        while pos + bs < limit and text[pos + bs] == "\\":
          bs += 1
        if pos + bs < limit and text[pos + bs] in ("n", "r") and bs % 2 == 1:
          return _fail(pos + bs - 1, True)
        if pos + bs < limit and text[pos + bs] == '"':
          if bs == 1:
            pos += 2
            continue
          return _fail(pos, True)
        if pos + bs < limit and text[pos + bs] == "'":
          if bs % 2 == 1:
            return _fail(pos, True)
          if (bs // 2) % 2 == 0:
            quote_char = None
          pos += bs + 1
          continue
        pos += bs
        continue
      if ch == "'" and not _is_cookie_apostrophe(
          text, pos, start, limit, closing=True
      ):
        quote_char = None
      pos += 1
    else:
      if ch == "\\":
        bs = 0
        while pos + bs < limit and text[pos + bs] == "\\":
          bs += 1
        if pos + bs < limit and text[pos + bs] in ("n", "r") and bs % 2 == 1:
          return _fail(pos + bs - 1, esc_quote_mode)
        if pos + bs < limit and text[pos + bs] == quote_char:
          if bs % 2 == 0:
            quote_char = None
          pos += bs + 1
          continue
        pos += bs
        continue
      if ch == quote_char and (
          quote_char != "'"
          or not _is_cookie_apostrophe(text, pos, start, limit, closing=True)
      ):
        quote_char = None
      pos += 1
  return _fail(pos, esc_quote_mode)


def _scan_unclosed_cookie_container_end(
    text: str, pos: int, *, esc_quote_mode: bool
) -> int:
  """Scans an unclosed container in a Cookie header up to a safe stop."""
  n = len(text)
  limit = min(n, pos + _MAX_KV_CONTAINER_SPAN)
  cur = pos
  while cur < limit:
    ch = text[cur]
    if ch in ("\r", "\n"):
      return cur
    if cur == pos and cur > 0 and text[cur - 1] == "\\":
      if _count_backslashes_ending_at(text, cur - 1) % 2 == 1:
        if ch in ("n", "r"):
          return cur - 1
        if ch == '"':
          cur += 1
          continue
    if ch == "\\":
      bs = 0
      while cur + bs < limit and text[cur + bs] == "\\":
        bs += 1
      if cur + bs < limit and text[cur + bs] in ("n", "r") and bs % 2 == 1:
        return cur + bs - 1
      if cur + bs < limit and text[cur + bs] == '"' and bs % 2 == 1:
        cur += bs + 1
        continue
      cur += bs
      continue
    if ch == '"':
      if (
          esc_quote_mode
          or cur + 1 == n
          or text[cur + 1] in ("}", "]")
          or _quote_opens_kv_at(
              text, cur, escaped_dq=False, allow_semicolon_key=True
          )
      ):
        return cur
    cur += 1
  return cur


_COOKIE_DIAG_SAFE_KEYS = frozenset(
    {
        "error",
        "err",
        "status",
        "code",
        "error_code",
        "status_code",
        "result",
        "reason",
        "message",
        "msg",
        "detail",
        "details",
        "note",
        "type",
        "level",
        "severity",
    }
)
_COOKIE_DIAG_SAFE_KEYS_SCAN_RE = re.compile(
    "|".join(
        re.escape(k)
        for k in sorted(_COOKIE_DIAG_SAFE_KEYS, key=len, reverse=True)
    ),
    re.IGNORECASE,
)


_COOKIE_DIAG_LABEL_PREFIX_RE = re.compile(
    r"^(?:error|err|warn(?:ing)?|status|reason|failed)\s*[:\-]\s*",
    re.IGNORECASE,
)


def _scrub_cookie_text_once(
    inner: str,
    *,
    _depth: int = 0,
    _cookie_depth: int = 0,
    esc_quote_mode: bool = False,
    cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    cache_key: tuple[int, int, bool] | None = None,
) -> tuple[str, str, str | None] | None:
  """Scrubs a cookie container interior once at bounded depth, with caching."""
  if (
      _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
  ):
    return None
  if cache is not None and cache_key is not None and cache_key in cache:
    return cache[cache_key]
  if esc_quote_mode:
    try:
      dec_inner = json.loads('"' + inner + '"')
    except ValueError:
      dec_inner = None
    if isinstance(dec_inner, str):
      scrubbed_dec = _scrub_text_at_depth(
          dec_inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      out_inner: str | None = (
          inner
          if scrubbed_dec == dec_inner
          else json.dumps(scrubbed_dec, ensure_ascii=inner.isascii())[1:-1]
      )
      res: tuple[str, str, str | None] = (dec_inner, scrubbed_dec, out_inner)
    else:
      cand_inner = _scrub_text_at_depth(
          inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      out_inner = (
          cand_inner
          if (
              cand_inner == inner
              or re.search(r'(?<!\\)(?:\\\\)*"', cand_inner) is None
          )
          else None
      )
      res = (inner, cand_inner, out_inner)
  else:
    scrubbed_dec = _scrub_text_at_depth(
        inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
    )
    res = (inner, scrubbed_dec, scrubbed_dec)
  if cache is not None and cache_key is not None:
    cache[cache_key] = res
  return res


def _is_safe_cookie_diag_str(
    val: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True only for strict diagnostic error codes or status tokens."""
  if (
      len(val) > 128
      or any(ch in val for ch in ("\n", "\r", "=", ";"))
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  s = val.strip()
  if not s:
    return False
  core = _COOKIE_DIAG_LABEL_PREFIX_RE.sub("", s, count=1).strip()
  if not (
      _CRITICAL_ERROR_MARKERS_RE.fullmatch(core) is not None
      or core.lower() in _SAFE_AUTH_STATUS_VALUES
      or core.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or _is_safe_cookie_diag_error_code(core)
  ):
    return False
  return (
      _scrub_text_at_depth(
          val, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == val
  )


def _is_clean_cookie_prose_str(
    val: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True when ``val`` is short, clean multi-word prose."""
  if (
      not val
      or len(val) > 128
      or any(ch in val for ch in ("\n", "\r", "=", ";"))
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  s = val.strip()
  if not any(c.isspace() for c in s):
    return False
  for w in s.split():
    if len(w) >= 24:
      return False
    if len(w) >= 16 and (
        (any(c.isupper() for c in w) and any(c.islower() for c in w))
        or (
            any(c.isdigit() for c in w)
            and (any(c.isupper() for c in w) or any(c.islower() for c in w))
        )
        or any(c in "+/=" for c in w)
    ):
      return False
  if _has_suspicious_cookie_diag_content(s):
    return False
  return (
      _scrub_text_at_depth(
          val, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == val
  )


def _decode_cookie_container_for_check(
    raw_cont: str, *, esc_quote_mode: bool = False
) -> str:
  """Unescapes escaped JSON quotes in a container slice for inspection."""
  if esc_quote_mode and '\\"' in raw_cont:
    try:
      dec = json.loads('"' + raw_cont + '"')
    except ValueError:
      return re.sub(r'\\(["\\\'/])', r"\1", raw_cont)
    if isinstance(dec, str):
      return dec
  return raw_cont


def _is_safe_cookie_diag_rhs(
    rhs: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True when a diagnostic key's value is safe and non-secret."""
  return (
      bool(rhs)
      and (
          _is_safe_cookie_diag_str(
              rhs, _depth=_depth, _cookie_depth=_cookie_depth
          )
          or _is_lower_cookie_diag_str(
              rhs, _depth=_depth, _cookie_depth=_cookie_depth
          )
          or _is_clean_cookie_prose_str(
              rhs, _depth=_depth, _cookie_depth=_cookie_depth
          )
          or (rhs.isdigit() and len(rhs) <= 6)
      )
      and not _has_suspicious_cookie_diag_content(rhs)
  )


def _is_safe_cookie_diag_quoted_val(
    val_str: str,
    had_esc: bool,
    *,
    allow_delim_literal: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  """Returns True when a quoted diagnostic value is safe and non-secret."""
  if had_esc or '"' in val_str or "\\" in val_str:
    return False
  if allow_delim_literal and val_str in ("}", ")"):
    return True
  val_len = len(val_str)
  for idx, ch in enumerate(val_str):
    if ch != "'":
      continue
    if not _is_cookie_apostrophe(val_str, idx, 0, val_len, closing=False):
      return False
    if idx + 1 < val_len and val_str[idx + 1].isalpha():
      suffix_m = re.match(
          r"(?:s|t|m|d|re|ve|ll|clock)(?![A-Za-z0-9_])",
          val_str[idx + 1 :].lower(),
      )
      if suffix_m is None:
        return False
      raw_suffix = val_str[idx + 1 : idx + 1 + suffix_m.end()]
      if raw_suffix != raw_suffix.lower():
        w_start = idx - 1
        while w_start > 0 and val_str[w_start - 1].isalpha():
          w_start -= 1
        prev_word = val_str[w_start:idx]
        if not (prev_word.isupper() and raw_suffix.isupper()):
          return False
    elif idx > 0 and val_str[idx - 1].lower() == "s":
      if idx + 1 < val_len and val_str[idx + 1] not in (" ", "\t"):
        return False
    else:
      return False
  return _is_safe_cookie_diag_rhs(
      val_str, _depth=_depth, _cookie_depth=_cookie_depth
  )


_COOKIE_RHS_DELIM_RE = re.compile(r"[,;}\])]")
_COOKIE_QUOTED_KEY_BEFORE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])['\"]?([A-Za-z_][A-Za-z0-9_.-]*)['\"]?\s*[:=]$"
)
_COOKIE_DIAG_URL_RE = re.compile(
    r"(?:https?://|mailto:)[^\s,;)}\]\"']+", re.IGNORECASE
)
_COOKIE_LONG_DIGITS_RE = re.compile(r"\b\d{5,}\b")
_COOKIE_REDACTED_KV_TRAILING_RE = re.compile(
    r"""(?<![A-Za-z0-9_.-])['"]?([A-Za-z_][A-Za-z0-9_.-]*)['"]?\s*[:=]\s*(?:(?:"\[REDACTED\]"|'\[REDACTED\]'|\[REDACTED\])(?:\s*\[REDACTED\])*)\s*(?!\[REDACTED\])([^\s,;}\])])"""
)
_COOKIE_REDACTED_SENSITIVE_KV_RE = re.compile(
    r"""(?<![A-Za-z0-9_.-])['"]?([A-Za-z_][A-Za-z0-9_.-]*)['"]?\s*[:=]\s*(?:(?:"\[REDACTED\]"|'\[REDACTED\]'|\[REDACTED\])(?:\s*\[REDACTED\])*)"""
)
_COOKIE_DIAG_CODE_WORD_RE = re.compile(
    r"(?:http|https|err|error|code|status|tls|ssl|utf|sha|md|base|ipv)"
    r"[_-]?\d{1,3}|v[1-9]|p[0-4]",
    re.IGNORECASE,
)
_COOKIE_DIAG_ERROR_CODE_WORD_RE = re.compile(
    r"(?:http|https|grpc|rpc|err|error|code|status|tls|ssl)" r"[_-]?\d{1,3}",
    re.IGNORECASE,
)
_COOKIE_DIAG_EXACT_SAFE_CODES = frozenset(
    {
        "err_name_not_resolved",
        "econnrefused",
        "econnreset",
        "etimedout",
        "enotfound",
        "epipe",
        "eagain",
        "ewouldblock",
        "eacces",
        "eperm",
        "enoent",
        "ebadf",
        "enomem",
        "efault",
        "ebusy",
        "eexist",
        "enodev",
        "einval",
        "emfile",
        "enfile",
        "enospc",
        "erofs",
        "edom",
        "erange",
        "ehostunreach",
        "ehostdown",
        "enetunreach",
        "enetdown",
        "enetreset",
        "eaddrinuse",
        "eaddrnotavail",
        "econnaborted",
        "enotconn",
        "eshutdown",
        "eproto",
        "eprotonosupport",
        "emsgsize",
        "edestaddrreq",
        "eintr",
        "eio",
        "eisdir",
        "enotdir",
        "eloop",
        "enametoolong",
        "eoverflow",
        "esrch",
        "echild",
        "edeadlk",
        "enosys",
        "enotempty",
        "eopnotsupp",
        "enotsup",
        "espipe",
        "estale",
        "etxtbsy",
        "exdev",
        "ecanceled",
        "eai_again",
        "eai_noname",
        "eai_fail",
        "eai_nodata",
        "eai_memory",
        "eai_service",
        "eai_socktype",
        "nxdomain",
        "servfail",
        "noerror",
        "formerr",
        "notimp",
        "yxdomain",
        "dns_probe_finished_nxdomain",
        "dns_probe_finished_no_internet",
        "dns_probe_possible",
    }
)
_COOKIE_DIAG_ERROR_CODE_PREFIXES = frozenset(
    {
        "err",
        "error",
        "http",
        "https",
        "grpc",
        "tls",
        "ssl",
        "bad",
        "resource",
        "deadline",
        "permission",
        "invalid",
        "service",
        "connection",
        "rate",
        "too",
        "out",
        "not",
        "already",
        "failed",
        "backend",
        "gateway",
        "upstream",
        "downstream",
    }
)


_COOKIE_DIAG_ERROR_CODE_EXTRA_PARTS = frozenset(
    {
        "too",
        "many",
        "redirect",
        "redirects",
        "aborted",
        "unreachable",
        "changed",
        "blocked",
        "disconnected",
        "empty",
        "incomplete",
        "insufficient",
        "address",
        "internet",
        "name",
        "resolved",
        "client",
        "by",
        "not",
        "out",
        "of",
        "range",
    }
)


_COOKIE_DIAG_SEP_RE = re.compile(r"[_-]+")
_COOKIE_SAFE_DIAG_CODE_PREFIXES = frozenset(
    {
        "diag",
        "error",
        "errors",
        "exit",
        "fault",
        "grpc",
        "http",
        "reason",
        "resp",
        "response",
        "result",
        "return",
        "smtp",
        "status",
    }
)


def _is_safe_cookie_diag_compound_parts(
    parts: list[str], *, allow_error_code_parts: bool = False
) -> bool:
  """Returns True when split compound tokens form a safe diagnostic code."""
  if len(parts) < 2:
    return False
  if any(p in ("code", "codes") for p in parts):
    if parts[-1] not in ("code", "codes"):
      return False
    return all(
        (
            (
                p in _COOKIE_SAFE_DIAG_CODE_PREFIXES
                or p in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
            )
            and not is_sensitive_key(p)
        )
        or (
            p.isascii() and p.isdigit() and len(p) == 3 and 100 <= int(p) <= 599
        )
        for p in parts[:-1]
    ) and any(not p.isdigit() for p in parts[:-1])
  return all(
      (
          (
              p in _COOKIE_DIAG_SAFE_WORDS
              or (
                  allow_error_code_parts
                  and p in _COOKIE_DIAG_ERROR_CODE_EXTRA_PARTS
              )
          )
          and not is_sensitive_key(p)
      )
      or (p.isascii() and p.isdigit() and len(p) == 3 and 100 <= int(p) <= 599)
      for p in parts
  ) and any(not p.isdigit() for p in parts)


def _is_safe_cookie_diag_error_code(core: str) -> bool:
  """Returns True when ``core`` is a safe HTTP/RPC diagnostic error code."""
  if not core or len(core) > 128:
    return False
  low = core.lower()
  if low in _COOKIE_DIAG_EXACT_SAFE_CODES:
    return True
  if (
      re.fullmatch(r"(?:tls|ssl|http)_\d{1,2}(?:_\d{1,2}){0,2}", low)
      is not None
  ):
    return True
  if _COOKIE_DIAG_ERROR_CODE_WORD_RE.fullmatch(core) is not None:
    return not is_sensitive_key(core)
  if (
      ("_" in core or "-" in core)
      and core[0] not in "_-"
      and core[-1] not in "_-"
  ):
    parts = [p for p in _COOKIE_DIAG_SEP_RE.split(low) if p]
    if (
        _is_safe_cookie_diag_compound_parts(
            parts,
            allow_error_code_parts=(
                parts[0] in _COOKIE_DIAG_ERROR_CODE_PREFIXES
            ),
        )
        and (
            any(p in _COOKIE_DIAG_LOWER_FAILURE_STATUSES for p in parts)
            or parts[0] in _COOKIE_DIAG_ERROR_CODE_PREFIXES
            or parts[-1] in ("code", "codes")
        )
        and not is_sensitive_key(core)
    ):
      return True
  return False


def _is_safe_redacted_cookie_key(key: str) -> bool:
  """Returns True when a redacted sensitive key name is non-secret."""
  if not is_sensitive_key(key) or len(key) > 64:
    return False
  digit_count = sum(c.isdigit() for c in key)
  if digit_count >= 4:
    return False
  if re.fullmatch(r"(?:0x)?[0-9a-fA-F]{8,}", key) is not None:
    return False
  if (
      digit_count > 0
      and any(c.isupper() for c in key)
      and any(c.islower() for c in key)
  ):
    return False
  return True


def _has_unredacted_cookie_kv_or_repr(
    candidate: str,
    inner: str,
    *,
    scrubbed_inner: str | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  """Returns True for repr-like quotes or non-safe unredacted key/value items."""
  if re.match(r"^[\[{(\s]*(?:[bBrRfFuU]{1,2})?['\"]", candidate) is not None:
    return True
  inner_len = len(inner)
  quoted_spans: list[tuple[int, int, str, bool]] = []
  unquoted_buf = list(inner)
  i = 0
  while i < inner_len:
    qch = inner[i]
    if qch not in ('"', "'"):
      i += 1
      continue
    if qch == "'" and _is_cookie_apostrophe(
        inner, i, 0, inner_len, closing=False
    ):
      i += 1
      continue
    q_start = i
    j = i + 1
    had_esc = False
    val_chars: list[str] = []
    closed = False
    while j < inner_len:
      c = inner[j]
      if c in ("\n", "\r"):
        return True
      if c == "\\":
        if j + 1 >= inner_len or inner[j + 1] in ("\n", "\r"):
          return True
        had_esc = True
        val_chars.append(inner[j + 1])
        j += 2
        continue
      if c == qch:
        if qch == "'" and _is_cookie_apostrophe(
            inner, j, 0, inner_len, closing=True
        ):
          val_chars.append(c)
          j += 1
          continue
        q_end = j + 1
        quoted_spans.append((q_start, q_end, "".join(val_chars), had_esc))
        unquoted_buf[q_start:q_end] = [" "] * (q_end - q_start)
        i = q_end
        closed = True
        break
      val_chars.append(c)
      j += 1
    if not closed:
      return True
  start_to_span = {qs: (qe, v, he) for qs, qe, v, he in quoted_spans}
  for q_start, q_end, val_str, had_esc in quoted_spans:
    a_pos = q_end
    while a_pos < inner_len and inner[a_pos].isspace():
      a_pos += 1
    b_end = q_start
    while b_end > 0 and inner[b_end - 1].isspace():
      b_end -= 1
    if (
        a_pos < inner_len
        and inner[a_pos] == ":"
        and not (b_end > 0 and inner[b_end - 1] in (":", "="))
    ):
      if had_esc:
        return True
      key = val_str.strip()
      rhs_pos = a_pos + 1
      while rhs_pos < inner_len and inner[rhs_pos].isspace():
        rhs_pos += 1
      if rhs_pos in start_to_span:
        nxt_end, _, _ = start_to_span[rhs_pos]
        t_pos = nxt_end
        while t_pos < inner_len and inner[t_pos].isspace():
          t_pos += 1
        if t_pos < inner_len and inner[t_pos] not in (",", ";", "}", "]", ")"):
          return True
      if is_sensitive_key(key):
        continue
      if key.lower() not in _COOKIE_DIAG_SAFE_KEYS:
        return True
      if rhs_pos in start_to_span:
        _, nxt_val, nxt_esc = start_to_span[rhs_pos]
        if not _is_safe_cookie_diag_quoted_val(
            nxt_val,
            nxt_esc,
            allow_delim_literal=True,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
        ):
          return True
      else:
        dm = _COOKIE_RHS_DELIM_RE.search(inner, rhs_pos)
        rhs = inner[
            rhs_pos : dm.start() if dm is not None else inner_len
        ].strip()
        if not _is_safe_cookie_diag_rhs(
            rhs, _depth=_depth, _cookie_depth=_cookie_depth
        ):
          return True
    elif b_end > 0 and inner[b_end - 1] in (":", "="):
      km = _COOKIE_QUOTED_KEY_BEFORE_RE.search(
          inner[max(0, b_end - 96) : b_end]
      )
      if km is None:
        return True
      t_pos = q_end
      while t_pos < inner_len and inner[t_pos].isspace():
        t_pos += 1
      if t_pos < inner_len and inner[t_pos] not in (",", ";", "}", "]", ")"):
        return True
      if is_sensitive_key(km.group(1)):
        continue
      if km.group(1).lower() not in _COOKIE_DIAG_SAFE_KEYS:
        return True
      if not _is_safe_cookie_diag_quoted_val(
          val_str,
          had_esc,
          allow_delim_literal=True,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
      ):
        return True
    else:
      if not _is_safe_cookie_diag_quoted_val(
          val_str, had_esc, _depth=_depth, _cookie_depth=_cookie_depth
      ):
        return True
  unquoted_inner = "".join(unquoted_buf)
  eq_matches = list(
      re.finditer(
          r"(?<![A-Za-z0-9_.-])([A-Za-z_][A-Za-z0-9_.-]*)\s*=",
          unquoted_inner,
      )
  )
  if len(eq_matches) != unquoted_inner.count("="):
    return True
  for m in eq_matches:
    key = m.group(1)
    if is_sensitive_key(key):
      continue
    v_pos = m.end()
    while v_pos < inner_len and inner[v_pos].isspace():
      v_pos += 1
    if key.lower() == "samesite":
      if v_pos < inner_len and inner[v_pos] in ('"', "'"):
        return True
      dm = _COOKIE_RHS_DELIM_RE.search(unquoted_inner, m.end())
      rhs = unquoted_inner[
          m.end() : dm.start() if dm is not None else inner_len
      ].strip()
      if not _is_safe_samesite_rhs(
          rhs, _depth=_depth, _cookie_depth=_cookie_depth
      ):
        return True
      continue
    if key.lower() not in _COOKIE_DIAG_SAFE_KEYS:
      return True
    if v_pos < inner_len and inner[v_pos] in ('"', "'"):
      continue
    dm = _COOKIE_RHS_DELIM_RE.search(unquoted_inner, m.end())
    rhs = unquoted_inner[
        m.end() : dm.start() if dm is not None else inner_len
    ].strip()
    if not _is_safe_cookie_diag_rhs(
        rhs, _depth=_depth, _cookie_depth=_cookie_depth
    ):
      return True
  for m in re.finditer(
      r"(?:^|[,;])\s*([A-Za-z0-9_.-]{1,25})\s*:\s*([^,;}\])]+)",
      unquoted_inner,
  ):
    key = m.group(1)
    rhs = m.group(2).strip()
    key_l = key.lower()
    if key_l in ("http", "https", "mailto") and (
        rhs.startswith("//") or key_l == "mailto"
    ):
      continue
    if (
        m.end(1) + 1 < inner_len
        and unquoted_inner[m.end(1)] == ":"
        and not unquoted_inner[m.end(1) + 1].isspace()
        and re.fullmatch(r"\d{1,2}", key) is not None
        and re.match(r"^\d{2}(?::\d{2})?(?:$|\s)", rhs) is not None
    ):
      continue
    if is_sensitive_key(key):
      continue
    colon_idx = unquoted_inner.find(":", m.end(1))
    if not rhs:
      v_pos = colon_idx + 1
      while v_pos < inner_len and inner[v_pos].isspace():
        v_pos += 1
      if v_pos < inner_len and inner[v_pos] in ('"', "'"):
        continue
    is_crit_colon = _CRITICAL_ERROR_MARKERS_RE.fullmatch(key) is not None
    if key_l not in _COOKIE_PROSE_NOTE_LABELS and not is_crit_colon:
      return True
    seg_text = m.group(0).lstrip(",; \t")
    if _has_suspicious_cookie_diag_content(seg_text):
      return True
    if not any(c.isspace() for c in rhs) and not (
        _is_safe_cookie_diag_str(
            rhs, _depth=_depth, _cookie_depth=_cookie_depth
        )
        or _is_lower_cookie_diag_str(
            rhs, _depth=_depth, _cookie_depth=_cookie_depth
        )
        or _is_safe_cookie_diag_word(rhs)
        or (rhs.isdigit() and len(rhs) == 3 and 100 <= int(rhs) <= 599)
    ):
      return True
  if scrubbed_inner is not None:
    post_scrub = scrubbed_inner
  else:
    if (
        _depth >= _MAX_EMBEDDED_JSON_DEPTH
        or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
    ):
      return True
    post_scrub = _scrub_text_at_depth(
        inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
    )
  for tm in _COOKIE_REDACTED_KV_TRAILING_RE.finditer(post_scrub):
    if is_sensitive_key(tm.group(1)):
      return True
  pre_redact_post = _COOKIE_REDACTED_SENSITIVE_KV_RE.sub(
      lambda m: (
          " " if _is_safe_redacted_cookie_key(m.group(1)) else m.group(0)
      ),
      post_scrub,
  )
  cleaned_post = pre_redact_post.replace("[REDACTED]", " ")
  if _has_suspicious_cookie_diag_content(
      pre_redact_post
  ) or _has_unallowlisted_standalone_cookie_item(cleaned_post):
    return True
  return False


def _is_safe_cookie_crit_container(
    raw_cont: str,
    *,
    esc_quote_mode: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    cache_key: Any = None,
    safe_crit_cache: dict[Any, bool] | None = None,
    scrubbed_cont_cache: dict[Any, tuple[str, str, str | None]] | None = None,
) -> bool:
  """Returns True when a container holds critical text without raw kv/repr."""
  if (
      _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
  ):
    return False
  if (
      safe_crit_cache is not None
      and cache_key is not None
      and cache_key in safe_crit_cache
  ):
    return safe_crit_cache[cache_key]
  candidate = _decode_cookie_container_for_check(
      raw_cont, esc_quote_mode=esc_quote_mode
  )
  if len(candidate) < 2:
    if safe_crit_cache is not None and cache_key is not None:
      safe_crit_cache[cache_key] = False
    return False
  inner = candidate[1:-1]
  if _CRITICAL_ERROR_MARKERS_RE.search(inner) is None:
    if safe_crit_cache is not None and cache_key is not None:
      safe_crit_cache[cache_key] = False
    return False
  scrub_res = _scrub_cookie_text_once(
      raw_cont[1:-1],
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      esc_quote_mode=esc_quote_mode,
      cache=scrubbed_cont_cache,
      cache_key=cache_key,
  )
  if scrub_res is None:
    if safe_crit_cache is not None and cache_key is not None:
      safe_crit_cache[cache_key] = False
    return False
  dec_inner, scrubbed_dec, _ = scrub_res
  is_safe = not _has_unredacted_cookie_kv_or_repr(
      candidate,
      inner,
      scrubbed_inner=(scrubbed_dec if dec_inner == inner else None),
      _depth=_depth,
      _cookie_depth=_cookie_depth,
  )
  if safe_crit_cache is not None and cache_key is not None:
    safe_crit_cache[cache_key] = is_safe
  return is_safe


_COOKIE_DIAG_SENSITIVE_STEMS = (
    "secret",
    "passwd",
    "password",
    "passphrase",
    "apikey",
    "privkey",
    "passcode",
    "bearer",
    "cookie",
    "credential",
    "token",
    "auth",
    "key",
    "jwt",
    "session",
)
_COOKIE_DIAG_SENSITIVE_STEMS_RE = re.compile(
    "|".join(
        re.escape(s)
        for s in sorted(_COOKIE_DIAG_SENSITIVE_STEMS, key=len, reverse=True)
    )
)
_COOKIE_VERSION_NUM_RE = re.compile(r"\d+(?:\.\d+){1,2}")
_COOKIE_WS_EQ_PROSE_CONNECTORS = frozenset(
    {
        "and",
        "or",
        "but",
        "nor",
        "yet",
        "which",
        "that",
        "when",
        "while",
        "where",
        "because",
        "although",
    }
)
_COOKIE_DIAG_SENSITIVE_LEAD_WORDS = frozenset(
    {
        "pin",
        "otp",
        "passcode",
        "cvv",
        "cvc",
        "ssn",
        "secret",
        "token",
        "password",
        "passwd",
        "passphrase",
        "pwd",
        "apikey",
        "credential",
        "bearer",
        "sid",
        "auth",
        "key",
        "jwt",
        "session",
        "code",
    }
)
_COOKIE_DIAG_SENSITIVE_BRIDGE_WORDS = frozenset(
    {
        "is",
        "was",
        "are",
        "were",
        "be",
        "been",
        "being",
        "has",
        "had",
        "for",
        "of",
        "in",
        "on",
        "to",
        "with",
        "at",
        "by",
        "from",
        "expired",
        "invalid",
        "missing",
        "required",
        "failed",
        "failure",
        "denied",
        "revoked",
        "rejected",
        "error",
        "err",
        "not",
        "empty",
        "bad",
        "mismatch",
        "exceeded",
        "unavailable",
        "unknown",
        "disabled",
        "closed",
        "stale",
        "rotation",
        "rotated",
        "refresh",
        "refreshed",
        "check",
        "checks",
        "validation",
        "valid",
        "through",
    }
)
_COOKIE_DIAG_LABEL_WORDS = frozenset(
    {
        "err",
        "error",
        "bad",
        "note",
        "notes",
        "detail",
        "details",
        "code",
        "msg",
        "message",
        "reason",
        "status",
        "warn",
        "warning",
        "info",
        "hint",
    }
)
_COOKIE_TECH_4DIGIT_PREV_WORDS = frozenset(
    {
        "port",
        "errno",
        "error",
        "err",
        "status",
        "http",
        "https",
        "grpc",
        "rpc",
        "tls",
        "ssl",
        "sql",
        "rfc",
        "iso",
        "ieee",
        "line",
        "timeout",
        "retry",
        "wait",
        "latency",
        "duration",
        "delay",
        "within",
        "max",
        "min",
        "limit",
        "size",
        "bytes",
    }
)
_COOKIE_TECH_4DIGIT_NEXT_UNITS = frozenset(
    {
        "ms",
        "msec",
        "msecs",
        "us",
        "ns",
        "s",
        "sec",
        "secs",
        "b",
        "kb",
        "kib",
        "mb",
        "mib",
        "gb",
        "gib",
        "bps",
        "kbps",
        "mbps",
        "gbps",
        "kbs",
        "mbs",
        "qps",
        "rps",
        "hz",
        "khz",
        "mhz",
        "bytes",
    }
)
_COOKIE_YEAR_PREV_PREPS = frozenset(
    {"in", "since", "until", "before", "after", "from", "year", "circa"}
)
_COOKIE_YEAR_GUARDED_PREPS = frozenset({"expired", "through", "copyright"})
_COOKIE_ENGLISH_CONTRACTION_RE = re.compile(
    r"(?i)(?:won|can|don|doesn|didn|isn|aren|wasn|weren|hasn|haven|hadn"
    r"|couldn|shouldn|wouldn|mustn)'t"
    r"|(?:i|you|we|they|he|she|it|that|there|what|who)'(?:m|re|ve|ll|d|s)"
    r"|o'clock"
)
_COOKIE_POSSESSIVE_WORD_RE = re.compile(r"([A-Za-z]{2,16})'s?")
_COOKIE_DURATION_TOKEN_RE = re.compile(
    r"\d{1,4}(?:ms|msec|msecs|us|ns|s|sec|secs|m|min|mins|h|hr|hrs|d)"
)
_COOKIE_DURATION_PREV_WORDS = frozenset(
    {
        "after",
        "in",
        "within",
        "for",
        "every",
        "under",
        "over",
        "timeout",
        "retry",
        "wait",
        "delay",
        "latency",
        "duration",
        "backoff",
        "exceeded",
        "elapsed",
        "took",
    }
)
_COOKIE_CLOUD_REGION_RE = re.compile(
    r"(?:us|eu|ap|sa|ca|me|af|asia|europe|australia|northamerica|southamerica)"
    r"-(?:central|east|west|north|south|northeast|southeast|northwest|southwest)"
    r"[1-9](?:-[a-z])?"
)
_COOKIE_PROTOCOL_PREV_WORDS = frozenset(
    {"tls", "ssl", "http", "https", "version", "protocol", "v"}
)
_COOKIE_TECH_VERSION_TOKEN_RE = re.compile(r"\d{1,2}\.\d{1,2}(?:\.\d{1,2})?")
_COOKIE_SAMESITE_ALLOWED_VALS = frozenset({"lax", "strict", "none"})
_COOKIE_SAMESITE_SAFE_TAILS = frozenset(
    {
        "enforced",
        "ignored",
        "blocked",
        "required",
        "applied",
        "enabled",
        "disabled",
        "only",
    }
)
_COOKIE_SAMESITE_ASSIGN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])SameSite\s*=\s*(?:Lax|Strict|None)(?=$|[\s,;)}\]])"
)
_COOKIE_MID_DIAG_EXTRA_WORDS = frozenset(
    {
        "attempt",
        "attempts",
        "card",
        "copyright",
        "deprecated",
        "enforced",
        "limit",
        "log",
        "max",
        "min",
        "region",
        "through",
        "valid",
        "version",
        "zone",
    }
)


def _is_safe_samesite_rhs(
    rhs: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True when ``rhs`` is a valid SameSite enum plus safe policy tail."""
  parts = rhs.split(None, 1)
  if not parts or parts[0].lower() not in _COOKIE_SAMESITE_ALLOWED_VALS:
    return False
  if len(parts) == 1:
    return True
  tail = parts[1].strip()
  if _has_suspicious_cookie_diag_content(tail):
    return False
  tail_words = [w for t in tail.split() if (w := t.strip(".,!?:()[]{}"))]
  if not tail_words:
    return False
  for i, tw in enumerate(tail_words):
    prev_tw = parts[0].lower() if i == 0 else tail_words[i - 1].lower()
    next_tw = tail_words[i + 1].lower() if i + 1 < len(tail_words) else ""
    if (
        tw.lower() not in _COOKIE_SAMESITE_SAFE_TAILS
        and not _is_allowed_cookie_diag_word_in_context(tw, prev_tw, next_tw)
    ):
      return False
  return (
      _scrub_text_at_depth(
          tail, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == tail
  )


def _is_safe_cookie_4digit_context(
    year: int,
    prev_w: str,
    next_w: str,
    *,
    before_toks: Sequence[str] = (),
) -> bool:
  """Returns True only when a 4-digit integer is clearly non-secret context."""
  if prev_w in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS or prev_w in (
      "detail",
      "details",
      "is",
      "was",
      "are",
      "were",
  ):
    return False
  if (
      next_w in _COOKIE_TECH_4DIGIT_NEXT_UNITS
      or prev_w in _COOKIE_TECH_4DIGIT_PREV_WORDS
  ):
    return True
  if 1970 <= year <= 2099:
    if prev_w in _COOKIE_YEAR_PREV_PREPS:
      return True
    if prev_w in _COOKIE_YEAR_GUARDED_PREPS:
      return not any(
          t.lower() in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS for t in before_toks
      )
  return False


_COOKIE_DIAG_PROSE_STOPWORDS = (
    frozenset(
        {
            "the",
            "a",
            "an",
            "is",
            "was",
            "for",
            "to",
            "in",
            "on",
            "of",
            "with",
            "from",
            "at",
            "by",
            "not",
            "no",
            "see",
            "please",
            "try",
            "again",
            "later",
            "occurred",
            "happened",
            "detected",
            "found",
            "returned",
            "received",
            "ok",
            "here",
            "now",
            "today",
            "response",
            "request",
            "value",
            "input",
            "output",
            "state",
            "header",
            "body",
            "line",
            "file",
            "path",
            "host",
            "port",
            "user",
            "client",
            "server",
            "service",
            "backend",
            "gateway",
            "network",
            "database",
            "query",
            "table",
            "schema",
            "config",
            "cert",
            "docs",
            "doc",
            "cookie",
            "cookies",
            "after",
            "before",
            "until",
            "since",
            "during",
            "without",
            "within",
            "into",
            "over",
            "under",
            "about",
            "through",
            "copyright",
            "deprecated",
            "enforced",
            "region",
            "zone",
            "attempt",
            "attempts",
            "card",
            "valid",
            "max",
            "min",
            "limit",
            "keyword",
            "keywords",
            "sessions",
        }
    )
    | _COOKIE_TECH_4DIGIT_NEXT_UNITS
)
_COOKIE_DIAG_WORD_SCAN_RE = re.compile(r"[^\s,;:=()\[\]{}\"']+")
_COOKIE_FOUR_DIGITS_RE = re.compile(r"\b(\d{4})\b")
_COOKIE_BARE_NOTE_NUM_RE = re.compile(r"\s*note\s+\d{1,4}\s*", re.IGNORECASE)
_COOKIE_SEG_SPLIT_RE = re.compile(r"[,;]")
_COOKIE_URL_LANG_LOCALE_RE = re.compile(r"[a-z]{2,3}(?:[-_][A-Za-z0-9]{2,4})?")
_COOKIE_URL_VERSION_VAL_RE = re.compile(r"v?\d{1,4}(?:\.\d{1,4}){0,2}")
_COOKIE_URL_SAFE_NAV_VALUES = frozenset(
    {
        "overview",
        "home",
        "index",
        "main",
        "help",
        "docs",
        "doc",
        "info",
        "status",
        "summary",
        "details",
        "detail",
        "logs",
        "metrics",
        "traces",
        "events",
        "settings",
        "general",
        "billing",
        "login",
    }
)
_COOKIE_DIAG_HTTP_CODE_PREFIXES = frozenset(
    {"status", "error", "err", "http", "https", "grpc", "rpc", "response"}
)


def _is_safe_cookie_diag_word(w_core: str) -> bool:
  """Returns True when ``w_core`` is a safe diagnostic word or code."""
  if (
      _CRITICAL_ERROR_MARKERS_RE.fullmatch(w_core) is not None
      or _is_safe_cookie_diag_error_code(w_core)
      or w_core.lower() in _COOKIE_DIAG_SAFE_WORDS
      or _COOKIE_DIAG_CODE_WORD_RE.fullmatch(w_core) is not None
  ):
    return True
  if "_" in w_core or "-" in w_core:
    parts = [p for p in _COOKIE_DIAG_SEP_RE.split(w_core.lower()) if p]
    if _is_safe_cookie_diag_compound_parts(parts):
      return True
  if "/" in w_core and "+" not in w_core and "=" not in w_core:
    parts = [p for p in w_core.split("/") if p]
    if len(parts) >= 2 and all(
        (
            p.lower() in _COOKIE_DIAG_SAFE_WORDS
            or (p.isdigit() and len(p) <= 3)
            or re.fullmatch(r"\d+\.\d+", p) is not None
        )
        and not is_sensitive_key(p)
        for p in parts
    ):
      return True
  return False


def _has_only_cookie_prose_apostrophes(text: str) -> bool:
  """Returns True when every single quote in ``text`` is a prose apostrophe."""
  if "'" not in text:
    return True
  for raw_tok in text.split():
    tok = raw_tok.strip(".,!?;:()[]{}")
    if "'" not in tok:
      continue
    if _COOKIE_ENGLISH_CONTRACTION_RE.fullmatch(tok) is not None:
      continue
    m = _COOKIE_POSSESSIVE_WORD_RE.fullmatch(tok)
    if m is not None:
      base = m.group(1)
      if (
          _is_safe_cookie_diag_word(base)
          or base.lower() in _COOKIE_DIAG_PROSE_STOPWORDS
          or base.lower() == "users"
      ):
        continue
    return False
  return True


def _is_single_suspicious_cookie_diag_word(w_core: str) -> bool:
  if not w_core or _is_safe_cookie_diag_word(w_core):
    return False
  w_low = w_core.lower()
  if (
      w_low not in ("cookies", "sessions")
      and len(w_low) >= 7
      and any(
          stem in w_low and len(w_low) > len(stem)
          for stem in _COOKIE_DIAG_SENSITIVE_STEMS
      )
  ):
    return True
  if len(w_core) >= 24:
    return True
  if any(ch in w_core for ch in ("_", "-", "+", "=", "/")):
    return True
  if re.fullmatch(r"(?:0x)?[0-9a-fA-F]{7,}", w_core) is not None:
    return True
  if len(w_core) >= 4 and w_core.isalpha() and w_core.isupper():
    return True
  has_upper = any(c.isupper() for c in w_core)
  has_lower = any(c.islower() for c in w_core)
  has_digit = any(c.isdigit() for c in w_core)
  if has_digit and (has_upper or has_lower):
    return True
  if len(w_core) >= 16 and has_upper and has_lower:
    return True
  if len(w_core) >= 6 and has_lower and any(c.isupper() for c in w_core[1:]):
    return True
  return False


def _has_suspicious_cookie_diag_word(text: str) -> bool:
  """Returns True when ``text`` contains a token-like or high-entropy word."""
  no_urls = _COOKIE_DIAG_URL_RE.sub(" ", text) if ":" in text else text
  for raw_sub in _COOKIE_SEG_SPLIT_RE.split(no_urls):
    has_safe_samesite = (
        "=" in raw_sub
        and _COOKIE_SAMESITE_ASSIGN_RE.search(raw_sub) is not None
    )
    words_found = _COOKIE_DIAG_WORD_SCAN_RE.findall(raw_sub)
    for idx_w, w in enumerate(words_found):
      w_core = w.rstrip(".,!?")
      if not w_core:
        continue
      if _is_safe_cookie_diag_word(w_core):
        continue
      prev_core = (
          words_found[idx_w - 1].rstrip(".,!?").lower() if idx_w > 0 else ""
      )
      if has_safe_samesite and w_core.lower() == "samesite":
        continue
      if (
          _COOKIE_DURATION_TOKEN_RE.fullmatch(w_core) is not None
          and prev_core in _COOKIE_DURATION_PREV_WORDS
      ):
        continue
      if _COOKIE_CLOUD_REGION_RE.fullmatch(
          w_core
      ) is not None and prev_core in ("region", "zone"):
        continue
      if _is_single_suspicious_cookie_diag_word(w_core):
        return True
  return False


_COOKIE_DIAG_LABEL_INDEX_WORDS = frozenset({"one", "two", "three"})


def _is_allowed_cookie_diag_arg(arg: str) -> bool:
  """Returns True when ``arg`` is an allowed single diagnostic argument."""
  if (
      _is_safe_cookie_diag_word(arg)
      or (arg.isdigit() and len(arg) == 3 and 100 <= int(arg) <= 599)
      or arg.lower() in _COOKIE_DIAG_PROSE_STOPWORDS
      or arg.lower() in _COOKIE_DIAG_LABEL_INDEX_WORDS
      or _COOKIE_ENGLISH_CONTRACTION_RE.fullmatch(arg) is not None
  ):
    return True
  m = _COOKIE_POSSESSIVE_WORD_RE.fullmatch(arg)
  if m is not None:
    base = m.group(1)
    return (
        _is_safe_cookie_diag_word(base)
        or base.lower() in _COOKIE_DIAG_PROSE_STOPWORDS
        or base.lower() == "users"
    )
  return False


def _is_allowed_cookie_diag_word_in_context(
    wi: str,
    prev_w: str,
    next_w: str,
    *,
    before_toks: Sequence[str] = (),
    after_toks: Sequence[str] = (),
) -> bool:
  """Returns True when ``wi`` is an allowed diagnostic token in context."""
  wi_low = wi.lower()
  if (
      wi_low in _COOKIE_DIAG_LABEL_WORDS
      or wi_low in _COOKIE_MID_DIAG_EXTRA_WORDS
      or _is_allowed_cookie_diag_arg(wi)
  ):
    return True
  after_low = [t.lower() for t in after_toks]
  if wi_low in ("session", "token", "auth", "cookie", "cookies") and (
      prev_w in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or next_w in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or (
          next_w in ("is", "was", "are", "were", "has", "must", "may")
          and len(after_low) >= 2
          and after_low[1] in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      )
      or (
          next_w in ("isn't", "wasn't", "aren't", "weren't")
          and len(after_low) >= 2
          and after_low[1] in ("valid", "active", "authorized")
      )
      or (
          next_w in ("is", "was", "are", "were")
          and len(after_low) >= 3
          and after_low[1] == "not"
          and after_low[2] in ("valid", "active", "authorized")
      )
  ):
    return True
  if (
      _COOKIE_DURATION_TOKEN_RE.fullmatch(wi) is not None
      and prev_w in _COOKIE_DURATION_PREV_WORDS
  ):
    return True
  if _COOKIE_CLOUD_REGION_RE.fullmatch(wi) is not None and prev_w in (
      "region",
      "zone",
  ):
    return True
  if _COOKIE_TECH_VERSION_TOKEN_RE.fullmatch(wi) is not None and (
      prev_w in _COOKIE_PROTOCOL_PREV_WORDS
      or next_w in ("required", "enforced", "only", "deprecated")
  ):
    return True
  if wi.isdigit():
    if (
        len(wi) <= 3
        and prev_w not in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
        and prev_w not in ("detail", "details", "is", "was", "are", "were")
    ):
      return True
    if len(wi) == 4 and _is_safe_cookie_4digit_context(
        int(wi), prev_w, next_w, before_toks=before_toks
    ):
      return True
  return False


def _has_suspicious_cookie_diag_content(text: str) -> bool:
  """Returns True when ``text`` contains suspicious words or secret patterns."""
  if _COOKIE_BARE_NOTE_NUM_RE.fullmatch(text) is not None:
    return False
  no_urls = _COOKIE_DIAG_URL_RE.sub(" ", text) if ":" in text else text
  sanitized = (
      no_urls.replace("[REDACTED]", " ") if "[REDACTED]" in no_urls else no_urls
  )
  if _has_suspicious_cookie_diag_word(sanitized):
    return True
  if _COOKIE_LONG_DIGITS_RE.search(sanitized) is not None:
    return True
  for raw_sub in _COOKIE_SEG_SPLIT_RE.split(sanitized):
    for dm in _COOKIE_FOUR_DIGITS_RE.finditer(raw_sub):
      before_toks = [
          t.strip(".,!?:;()[]{}\"'")
          for t in raw_sub[: dm.start()].split()
          if t.strip(".,!?:;()[]{}\"'")
      ]
      after_toks = [
          t.strip(".,!?:;()[]{}\"'")
          for t in raw_sub[dm.end() :].split()
          if t.strip(".,!?:;()[]{}\"'")
      ]
      prev_w = before_toks[-1].lower() if before_toks else ""
      next_w = after_toks[0].lower() if after_toks else ""
      if not _is_safe_cookie_4digit_context(
          int(dm.group(1)), prev_w, next_w, before_toks=before_toks
      ):
        return True
  if any(c.isspace() for c in no_urls):
    norm_toks = []
    for tok in no_urls.split():
      if tok == "[REDACTED]" or tok.strip(".,!?;:()\"'") == "[REDACTED]":
        norm_toks.append("[REDACTED]")
      else:
        norm_toks.append(tok.strip(".,!?;:()[]{}\"'").lower())
    for idx in range(len(norm_toks) - 1):
      if norm_toks[idx] in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS:
        k = idx + 1
        while (
            k < len(norm_toks)
            and norm_toks[k] in _COOKIE_DIAG_SENSITIVE_BRIDGE_WORDS
        ):
          k += 1
        if k < len(norm_toks):
          after = norm_toks[k]
          if after in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS and (
              k + 1 < len(norm_toks)
              or (
                  idx > 0
                  and norm_toks[idx - 1] in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
              )
          ):
            continue
          if (
              norm_toks[idx] == "code"
              and k == idx + 1
              and idx > 0
              and norm_toks[idx - 1] in _COOKIE_DIAG_HTTP_CODE_PREFIXES
              and after.isdigit()
              and len(after) == 3
              and 100 <= int(after) <= 599
          ):
            continue
          if (
              norm_toks[idx]
              in ("token", "session", "auth", "cookie", "cookies")
              and after in ("isn't", "wasn't", "aren't", "weren't", "not")
              and k + 1 < len(norm_toks)
              and norm_toks[k + 1] in ("valid", "active", "authorized")
          ):
            continue
          if (
              after
              and after != "[REDACTED]"
              and not _is_safe_cookie_diag_word(after)
              and after not in _COOKIE_DIAG_PROSE_STOPWORDS
          ):
            return True
  if any(c.isspace() for c in sanitized):
    for raw_seg in _COOKIE_SEG_SPLIT_RE.split(sanitized):
      seg_words = [
          t.strip(".,!?:()[]{}\"'")
          for t in raw_seg.strip().split()
          if t.strip(".,!?:()[]{}\"'")
      ]
      if len(seg_words) < 2:
        continue
      head = seg_words[0]
      is_label_head = head.lower() in _COOKIE_DIAG_LABEL_WORDS
      is_crit_head = _CRITICAL_ERROR_MARKERS_RE.fullmatch(head) is not None
      if not (is_label_head or is_crit_head):
        continue
      for i in range(1, len(seg_words)):
        wi = seg_words[i]
        prev_w = seg_words[i - 1].lower()
        next_w = seg_words[i + 1].lower() if i + 1 < len(seg_words) else ""
        if _is_allowed_cookie_diag_word_in_context(
            wi,
            prev_w,
            next_w,
            before_toks=seg_words[:i],
            after_toks=seg_words[i + 1 :],
        ):
          continue
        return True
  return False


def _has_unallowlisted_standalone_cookie_item(text: str) -> bool:
  """Returns True when a standalone delimited item is not allowlisted."""
  no_urls = _COOKIE_DIAG_URL_RE.sub(" ", text)
  for raw_seg in re.split(r"[,;]", no_urls):
    seg = raw_seg.strip()
    if (
        not seg
        or "=" in seg
        or ":" in seg
        or "[REDACTED]" in seg
        or any(c.isspace() for c in seg)
    ):
      continue
    seg_core = seg.rstrip(".,!?")
    if not seg_core:
      continue
    if _is_safe_cookie_diag_word(seg_core) or (
        seg_core.isdigit()
        and len(seg_core) == 3
        and 100 <= int(seg_core) <= 599
    ):
      continue
    return True
  return False


def _is_scrubbed_cookie_diag_crit_str(
    val: str, scrubbed: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True when a critical JSON diagnostic string is safe to keep."""
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  if not (scrubbed != val or "=" in val or ";" in val or "[REDACTED]" in val):
    return False
  if (
      _CRITICAL_ERROR_MARKERS_RE.search(scrubbed) is None
      or _scrub_text_at_depth(
          scrubbed, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      != scrubbed
      or _has_unredacted_cookie_kv_or_repr(
          "",
          scrubbed,
          scrubbed_inner=scrubbed,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
      )
  ):
    return False
  eq_matches = list(
      re.finditer(
          r"(?<![A-Za-z0-9_.-])([A-Za-z_][A-Za-z0-9_.-]*)\s*=", scrubbed
      )
  )
  if len(eq_matches) != scrubbed.count("="):
    return False
  for m in eq_matches:
    key = m.group(1)
    if key.lower() in _COOKIE_DIAG_SAFE_KEYS:
      continue
    if not is_sensitive_key(key):
      return False
    after_eq = scrubbed[m.end() :].lstrip()
    if (
        re.match(
            r"""(?:["']?\[REDACTED\]["']?)(?=$|[\s,;.)\]}])""",
            after_eq,
        )
        is None
    ):
      return False
  if scrubbed == val and "=" not in val and "[REDACTED]" not in val:
    for seg in scrubbed.split(";"):
      s = seg.strip()
      if s and not (
          _is_safe_cookie_diag_str(
              s, _depth=_depth, _cookie_depth=_cookie_depth
          )
          or _is_lower_cookie_diag_str(
              s, _depth=_depth, _cookie_depth=_cookie_depth
          )
          or _is_clean_cookie_prose_str(
              s, _depth=_depth, _cookie_depth=_cookie_depth
          )
      ):
        return False
  pre_redact = _COOKIE_REDACTED_SENSITIVE_KV_RE.sub(
      lambda m: (
          " " if _is_safe_redacted_cookie_key(m.group(1)) else m.group(0)
      ),
      scrubbed,
  )
  cleaned = pre_redact.replace("[REDACTED]", " ")
  if any(ch in cleaned for ch in ("{", "}", "[", "]")):
    return False
  return not (
      _has_suspicious_cookie_diag_content(pre_redact)
      or _has_unallowlisted_standalone_cookie_item(cleaned)
  )


def _scrub_cookie_diag_json_value(
    val: Any, *, key_low: str = "", _depth: int = 0, _cookie_depth: int = 0
) -> Any:
  """Scrubs a JSON diagnostic value using strict key and value allowlists."""
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return "[REDACTED]"
  if val is None or isinstance(val, bool):
    return val
  if isinstance(val, int):
    if key_low in {"code", "status", "error_code"} and 0 <= val <= 999999:
      return val
    return "[REDACTED]"
  if isinstance(val, str):
    if (
        _is_safe_cookie_diag_str(
            val, _depth=_depth, _cookie_depth=_cookie_depth
        )
        or _is_lower_cookie_diag_str(
            val, _depth=_depth, _cookie_depth=_cookie_depth
        )
        or _is_clean_cookie_prose_str(
            val, _depth=_depth, _cookie_depth=_cookie_depth
        )
    ):
      return val
    if (
        len(val) <= 512
        and not any(ch in val for ch in ("\n", "\r"))
        and _CRITICAL_ERROR_MARKERS_RE.search(val) is not None
    ):
      scrubbed = _scrub_text_at_depth(
          val, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      if (
          scrubbed != val
          and (
              _is_safe_cookie_diag_str(
                  scrubbed, _depth=_depth, _cookie_depth=_cookie_depth
              )
              or _is_lower_cookie_diag_str(
                  scrubbed, _depth=_depth, _cookie_depth=_cookie_depth
              )
              or _is_clean_cookie_prose_str(
                  scrubbed, _depth=_depth, _cookie_depth=_cookie_depth
              )
          )
      ) or _is_scrubbed_cookie_diag_crit_str(
          val, scrubbed, _depth=_depth, _cookie_depth=_cookie_depth
      ):
        return scrubbed
    return "[REDACTED]"
  if isinstance(val, list):
    return [
        _scrub_cookie_diag_json_value(
            item, _depth=_depth, _cookie_depth=_cookie_depth
        )
        for item in val
    ]
  if isinstance(val, dict):
    return {
        k: (
            _scrub_cookie_diag_json_value(
                v,
                key_low=str(k).lower(),
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            if str(k).lower() in _COOKIE_DIAG_SAFE_KEYS
            else "[REDACTED]"
        )
        for k, v in val.items()
    }
  return "[REDACTED]"


_COOKIE_DIAG_LOWER_FAILURE_STATUSES = frozenset(
    {
        "failed",
        "failure",
        "error",
        "denied",
        "rejected",
        "revoked",
        "expired",
        "invalid",
        "missing",
        "required",
        "timeout",
        "timed_out",
        "unauthorized",
        "unauthenticated",
        "forbidden",
        "declined",
        "canceled",
        "cancelled",
        "blocked",
        "throttled",
        "unavailable",
        "aborted",
        "unimplemented",
        "exhausted",
        "refused",
        "disconnected",
        "overloaded",
        "offline",
        "unreachable",
        "degraded",
        "corrupt",
        "corrupted",
        "malformed",
        "conflict",
        "suspended",
        "unsupported",
        "deprecated",
        "mismatch",
        "deadlock",
        "bad",
    }
)
_COOKIE_DIAG_SAFE_WORDS = (
    _SAFE_AUTH_STATUS_VALUES
    | _COOKIE_DIAG_LOWER_FAILURE_STATUSES
    | _COOKIE_DIAG_SAFE_KEYS
    | frozenset(
        {
            "note",
            "notes",
            "info",
            "warn",
            "warning",
            "hint",
            "tip",
            "action",
            "error",
            "err",
            "reason",
            "status",
            "detail",
            "details",
            "msg",
            "authorization",
            "authentication",
            "authenticated",
            "authenticate",
            "authoritative",
            "caller",
            "lacks",
            "access",
            "message",
            "service",
            "unavailable",
            "available",
            "down",
            "up",
            "backend",
            "frontend",
            "upstream",
            "downstream",
            "gateway",
            "proxy",
            "bad",
            "resource",
            "exhausted",
            "connection",
            "connect",
            "disconnected",
            "refused",
            "reset",
            "closed",
            "invalid",
            "argument",
            "arguments",
            "request",
            "requests",
            "response",
            "timeout",
            "timed",
            "deadline",
            "exceeded",
            "permission",
            "denied",
            "rate",
            "limit",
            "limited",
            "internal",
            "external",
            "network",
            "server",
            "client",
            "storage",
            "database",
            "query",
            "payment",
            "card",
            "stock",
            "out",
            "of",
            "not",
            "found",
            "empty",
            "missing",
            "malformed",
            "corrupt",
            "corrupted",
            "conflict",
            "aborted",
            "precondition",
            "unimplemented",
            "unknown",
            "retry",
            "retryable",
            "transient",
            "overloaded",
            "congestion",
            "quota",
            "billing",
            "suspended",
            "maintenance",
            "offline",
            "degraded",
            "unreachable",
            "unsupported",
            "deprecated",
            "too",
            "many",
            "large",
            "long",
            "slow",
            "latency",
            "handshake",
            "certificate",
            "expired",
            "revoked",
            "mismatch",
            "failed",
            "failure",
            "errors",
            "critical",
            "fatal",
            "panic",
            "exception",
            "overflow",
            "underflow",
            "memory",
            "disk",
            "space",
            "full",
            "lock",
            "locked",
            "deadlock",
            "busy",
            "stale",
            "duplicate",
            "already",
            "exists",
            "range",
            "data",
            "loss",
            "checksum",
            "parse",
            "syntax",
            "schema",
            "type",
            "value",
            "field",
            "header",
            "body",
            "payload",
            "stream",
            "socket",
            "port",
            "host",
            "dns",
            "tls",
            "ssl",
            "http",
            "https",
            "grpc",
            "rpc",
            "sql",
            "api",
            "json",
            "xml",
            "utf",
            "eof",
            "oom",
            "read",
            "write",
            "only",
            "non",
            "self",
            "signed",
            "plain",
            "text",
            "application",
            "html",
            "css",
            "csv",
            "binary",
            "octet",
            "fail",
            "version",
            "interference",
            "resolved",
            "probe",
            "finished",
            "nxdomain",
            "servfail",
            "noerror",
            "internet",
            "again",
            "noname",
            "nodata",
            "socktype",
            "gone",
            "wait",
            "open",
            "sync",
            "ping",
            "pong",
            "time",
            "size",
            "load",
            "pool",
            "task",
            "step",
            "line",
            "file",
            "path",
            "list",
            "item",
            "node",
            "edge",
            "peer",
            "link",
            "send",
            "recv",
            "done",
            "live",
            "safe",
            "zero",
            "next",
            "prev",
            "last",
            "head",
            "tail",
            "exit",
            "halt",
            "stop",
            "init",
            "boot",
            "drop",
            "skip",
            "trim",
            "void",
            "diag",
            "unit",
            "span",
            "turn",
            "tool",
            "call",
            "logs",
            "seen",
            "view",
            "mode",
            "root",
            "true",
            "false",
            "null",
            "none",
            "jobs",
            "cert",
            "authority",
            "common",
            "name",
            "date",
            "detected",
            "verification",
            "verify",
            "verified",
            "unverified",
            "chain",
            "trust",
            "untrusted",
            "subject",
            "issuer",
            "hostname",
            "protocol",
            "cipher",
            "weak",
            "ephemeral",
            "alpn",
            "sni",
            "ocsp",
            "crl",
            "pinning",
            "constraint",
            "serialization",
            "rollback",
            "transaction",
            "deadlocked",
            "contention",
            "starvation",
            "exhaustion",
            "saturation",
            "throttling",
            "backpressure",
            "circuit",
            "breaker",
            "fallback",
            "degradation",
            "outage",
            "unhealthy",
            "healthy",
            "ready",
            "liveness",
            "readiness",
            "startup",
            "shutdown",
            "termination",
            "killed",
            "evicted",
            "preempted",
            "crashed",
            "truncated",
            "oversized",
            "undersized",
        }
    )
)


_COOKIE_DIAG_LOWER_WORD_RE = re.compile(r"(?:[a-z]+|[A-Z][a-z]+|[A-Z]{2,8})")


def _is_lower_cookie_diag_str(
    val: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  if (
      not val
      or len(val) > 128
      or "\n" in val
      or "\r" in val
      or "=" in val
      or ";" in val
  ):
    return False
  s = val.strip()
  if not s or _has_suspicious_cookie_diag_content(s):
    return False
  core = (
      _COOKIE_DIAG_LABEL_PREFIX_RE.sub("", s, count=1).strip()
      if (":" in s or "-" in s)
      else s
  )
  if not core or (core != s and _has_suspicious_cookie_diag_content(core)):
    return False
  if (
      core.lower() not in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      and not _is_safe_cookie_diag_error_code(core)
  ):
    words = core.split()
    if not (
        1 <= len(words) <= 6
        and any(w.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES for w in words)
        and all(
            _COOKIE_DIAG_LOWER_WORD_RE.fullmatch(w) is not None
            or _is_safe_cookie_diag_word(w)
            or (w.isdigit() and len(w) == 3 and 100 <= int(w) <= 599)
            for w in words
        )
    ):
      return False
  return (
      _scrub_text_at_depth(
          val, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == val
  )


def _has_lower_failure_status_in_safe_json(
    val: Any,
    _json_depth: int = 0,
    *,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  if (
      _json_depth > 8
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or not isinstance(val, dict)
  ):
    return False
  for k, v in val.items():
    if str(k).lower() not in _COOKIE_DIAG_SAFE_KEYS:
      continue
    if isinstance(v, str) and _is_lower_cookie_diag_str(
        v, _depth=_depth, _cookie_depth=_cookie_depth
    ):
      return True
    if isinstance(v, dict) and _has_lower_failure_status_in_safe_json(
        v, _json_depth + 1, _depth=_depth, _cookie_depth=_cookie_depth
    ):
      return True
    if isinstance(v, list) and any(
        (
            isinstance(el, str)
            and _is_lower_cookie_diag_str(
                el, _depth=_depth, _cookie_depth=_cookie_depth
            )
        )
        or (
            isinstance(el, dict)
            and _has_lower_failure_status_in_safe_json(
                el, _json_depth + 1, _depth=_depth, _cookie_depth=_cookie_depth
            )
        )
        for el in v
    ):
      return True
  return False


def _scrub_cookie_diag_json_dict(
    parsed: dict[str, Any],
    *,
    ensure_ascii: bool,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> str | None:
  scrubbed_dict: dict[str, Any] = {}
  changed = False
  for k, v in parsed.items():
    k_low = str(k).lower()
    if k_low in _COOKIE_DIAG_SAFE_KEYS:
      sv = _scrub_cookie_diag_json_value(
          v, key_low=k_low, _depth=_depth, _cookie_depth=_cookie_depth
      )
      if sv != v or type(sv) is not type(v):
        changed = True
    else:
      sv = "[REDACTED]"
      changed = True
    scrubbed_dict[k] = sv
  if not changed:
    return None
  return json.dumps(scrubbed_dict, ensure_ascii=ensure_ascii)


def _scan_cookie_diag_container_end(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
) -> tuple[int, str | None] | None:
  """Returns ``(end, scrubbed_or_none)`` for a balanced diagnostic container."""
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or pos >= len(text)
      or text[pos] not in ("{", "[", "(")
  ):
    return None
  if diag_cont_cache is not None:
    cache_key = (pos, in_escaped_json, cont_end_fn is not None)
    if cache_key in diag_cont_cache:
      return diag_cont_cache[cache_key]
    res = _scan_cookie_diag_container_end_uncached(
        text,
        pos,
        in_escaped_json=in_escaped_json,
        cont_end_fn=cont_end_fn,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
    )
    diag_cont_cache[cache_key] = res
    return res
  return _scan_cookie_diag_container_end_uncached(
      text,
      pos,
      in_escaped_json=in_escaped_json,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
  )


def _scan_cookie_diag_container_end_uncached(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
) -> tuple[int, str | None] | None:
  if cont_end_fn is not None:
    cont_end = cont_end_fn(pos)
    esc_quote_mode = in_escaped_json or (
        cont_end is not None
        and _is_local_edq_cookie_container(text[pos:cont_end])
    )
  else:
    cont_end, _, esc_quote_mode = _find_cookie_diag_container_end(
        text,
        pos,
        max_len=65536,
        esc_quote_mode=in_escaped_json,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
    )
  if cont_end is None:
    return None
  cont_text = text[pos:cont_end]
  if esc_quote_mode:
    try:
      candidate = json.loads('"' + cont_text + '"')
    except ValueError:
      return None
    if not isinstance(candidate, str):
      return None
  else:
    candidate = cont_text
  if "\n" in candidate or "\r" in candidate:
    return None
  has_crit = _CRITICAL_ERROR_MARKERS_RE.search(candidate) is not None
  str_ok = _is_safe_cookie_diag_str if has_crit else _is_lower_cookie_diag_str
  if candidate.startswith("{"):
    if (
        not has_crit
        and '"' in candidate
        and "\\" not in candidate
        and _COOKIE_DIAG_SAFE_KEYS_SCAN_RE.search(candidate) is None
    ):
      return None

    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
      out_obj: dict[str, Any] = {}
      for k, v in pairs:
        if k in out_obj:
          raise ValueError("duplicate key")
        out_obj[k] = v
      return out_obj

    try:
      parsed = json.loads(candidate, object_pairs_hook=_no_dup_pairs)
    except (ValueError, RecursionError):
      if candidate.startswith("{") and candidate.endswith("}"):
        inner = candidate[1:-1].strip()
        if not any(ch in inner for ch in ('"', "'", ":", "=")) and str_ok(
            inner, _depth=_depth, _cookie_depth=_cookie_depth
        ):
          return (cont_end, None)
      return None
    if not isinstance(parsed, dict):
      return None
    if not has_crit and (
        not parsed
        or not _has_lower_failure_status_in_safe_json(
            parsed, _depth=_depth, _cookie_depth=_cookie_depth
        )
    ):
      return None
    scrubbed = _scrub_cookie_diag_json_dict(
        parsed,
        ensure_ascii=cont_text.isascii(),
        _depth=_depth,
        _cookie_depth=_cookie_depth,
    )
    if scrubbed is None:
      return (cont_end, None)
  elif candidate and candidate[0] in ("[", "("):
    inner = candidate[1:-1].strip()
    if str_ok(inner, _depth=_depth, _cookie_depth=_cookie_depth):
      return (cont_end, None)
    if (
        len(inner) >= 2
        and inner[0] == inner[-1]
        and inner[0] in ('"', "'")
        and inner[0] not in inner[1:-1]
        and str_ok(inner[1:-1], _depth=_depth, _cookie_depth=_cookie_depth)
    ):
      return (cont_end, None)
    if candidate[0] == "[":
      try:
        parsed = json.loads(candidate)
      except (ValueError, RecursionError):
        return None
      if isinstance(parsed, list) and parsed:
        if all(
            isinstance(el, str)
            and str_ok(el, _depth=_depth, _cookie_depth=_cookie_depth)
            for el in parsed
        ):
          return (cont_end, None)
        if has_crit:
          scrubbed_list = [
              _scrub_cookie_diag_json_value(
                  el, _depth=_depth, _cookie_depth=_cookie_depth
              )
              for el in parsed
          ]
          if scrubbed_list == parsed:
            return (cont_end, None)
          scrubbed = json.dumps(scrubbed_list, ensure_ascii=cont_text.isascii())
        else:
          return None
      else:
        return None
    else:
      return None
  else:
    return None
  if esc_quote_mode:
    return (
        cont_end,
        json.dumps(scrubbed, ensure_ascii=cont_text.isascii())[1:-1],
    )
  return (cont_end, scrubbed)


def _skip_cookie_hws(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    allow_eq_ls: bool = False,
) -> int:
  """Advances past horizontal whitespace (and escaped \\t when in JSON)."""
  n = len(text)
  p = pos
  while p < n:
    ch = text[p]
    if ch in (" ", "\t") or ch in _NON_ASCII_UNICODE_HWS:
      p += 1
    elif allow_eq_ls and ch in ("\u2028", "\u2029"):
      p += 1
    elif in_escaped_json and ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and p + bs < n and text[p + bs] == "t":
        p += bs + 1
        continue
      break
    else:
      break
  return p


def _is_cookie_header_end(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``pos`` is at a Cookie header terminator."""
  n = len(text)
  p = pos
  while True:
    if p >= n:
      return True
    ch = text[p]
    if ch in ("\r", "\n", "\u2028", "\u2029", ";", ")", "]", "}"):
      return True
    if in_escaped_json and ch == '"':
      return True
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      after = p + bs
      if bs % 2 == 1:
        if after < n and text[after] in ("r", "n"):
          return True
        if in_escaped_json:
          if after < n and text[after] == "t":
            p = _skip_cookie_hws(text, after + 1, in_escaped_json=True)
            continue
          return False
        if after < n and text[after] == "t":
          return False
        p = _skip_cookie_hws(text, after, in_escaped_json=False)
        continue
      p = _skip_cookie_hws(text, after, in_escaped_json=in_escaped_json)
      continue
    return False


def _skip_cookie_benign_bs_runs(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> int:
  """Skips benign backslash runs and trailing horizontal whitespace."""
  n = len(text)
  p = pos
  while p < n and text[p] == "\\":
    bs = 0
    while p + bs < n and text[p + bs] == "\\":
      bs += 1
    after = p + bs
    if bs % 2 == 1:
      if in_escaped_json:
        if after < n and text[after] == "t":
          p = _skip_cookie_hws(text, after + 1, in_escaped_json=True)
          continue
        if after < n and text[after] in ("r", "n", '"') and bs > 1:
          p += bs - 1
        break
      if after < n and text[after] in ("r", "n", "t", '"', "'"):
        if bs > 1:
          p += bs - 1
        break
      p = _skip_cookie_hws(text, after, in_escaped_json=False)
      continue
    p = _skip_cookie_hws(text, after, in_escaped_json=in_escaped_json)
  return p


def _advance_cookie_sep(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    allow_comma: bool = True,
    allow_bs: bool = True,
) -> tuple[int, bool, bool]:
  """Advances past Kleene-closed Cookie separators and horizontal whitespace."""
  n = len(text)
  p = pos
  saw_semi = False
  saw_comma = False
  while p < n:
    ch = text[p]
    if ch == " " or ch == "\t" or ch in _NON_ASCII_UNICODE_HWS:
      p += 1
      continue
    if ch == ";":
      saw_semi = True
      p += 1
      continue
    if allow_comma and ch == ",":
      saw_comma = True
      p += 1
      continue
    if ch == "\\":
      nxt_p = _skip_cookie_hws(text, p, in_escaped_json=in_escaped_json)
      if nxt_p != p:
        p = nxt_p
        continue
      if allow_bs:
        probe = _skip_cookie_benign_bs_runs(
            text, p, in_escaped_json=in_escaped_json
        )
        if (
            probe > p
            and probe < n
            and (text[probe] == ";" or (allow_comma and text[probe] == ","))
        ):
          p = probe
          continue
    break
  return p, saw_semi, saw_comma


_COOKIE_PROSE_NOTE_LABELS = frozenset(
    {
        "note",
        "notes",
        "info",
        "warn",
        "warning",
        "hint",
        "tip",
        "action",
        "error",
        "err",
        "reason",
        "status",
        "detail",
        "details",
        "msg",
        "message",
    }
)
_PROSE_JSON_OBJ_TAG = object()


def _is_clean_colon_note(
    seg: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True for clean prose ``label: note`` segments."""
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  m = re.fullmatch(
      r"\s*([A-Za-z_][A-Za-z0-9_-]{0,24})\s*:\s*([^=:{}[\]\"']+)", seg
  )
  if (
      m is None
      or _scrub_text_at_depth(
          seg, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      != seg
  ):
    return False
  label = m.group(1).lower()
  if label not in _COOKIE_PROSE_NOTE_LABELS:
    return False
  rhs = m.group(2).strip()
  if any(c.isspace() for c in rhs):
    return not _has_suspicious_cookie_diag_content(seg)
  return (
      _is_safe_cookie_diag_word(rhs)
      or (rhs.isdigit() and len(rhs) == 3 and 100 <= int(rhs) <= 599)
      or _is_safe_cookie_diag_str(
          rhs, _depth=_depth, _cookie_depth=_cookie_depth
      )
  )


_COOKIE_URL_SAFE_QUERY_KEYS = frozenset(
    {"lang", "hl", "locale", "v", "page", "tab"}
)


def _is_cookie_url_paren(
    inner: str,
    *,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  """Returns True when ``inner`` looks like a plain URL or mailto reference."""
  if '"' in inner or "'" in inner:
    return False
  if "=" not in inner:
    return (
        "://" in inner
        or inner.lstrip().lower().startswith(("http:", "https:", "mailto:"))
    ) and not _has_suspicious_cookie_diag_content(inner)
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or inner != inner.strip()
      or any(c.isspace() for c in inner)
      or not inner.lower().startswith(("http://", "https://", "mailto:"))
      or _has_suspicious_cookie_diag_content(inner)
  ):
    return False
  try:
    parsed = urllib.parse.urlsplit(inner)
  except ValueError:
    return False
  if (
      not parsed.query
      or "=" in parsed.netloc
      or "=" in parsed.path
      or "=" in parsed.fragment
  ):
    return False
  params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
  if not params:
    return False
  for qk, qv in params:
    qk_low = qk.lower()
    if is_sensitive_key(qk) or (
        qk_low not in _COOKIE_DIAG_SAFE_KEYS
        and qk_low not in _COOKIE_URL_SAFE_QUERY_KEYS
    ):
      return False
    if qv and not (
        _is_safe_cookie_diag_rhs(qv, _depth=_depth, _cookie_depth=_cookie_depth)
        or (
            qk_low in ("lang", "hl", "locale")
            and _COOKIE_URL_LANG_LOCALE_RE.fullmatch(qv) is not None
            and not is_sensitive_key(qv)
        )
        or (
            qk_low == "v"
            and _COOKIE_URL_VERSION_VAL_RE.fullmatch(qv) is not None
        )
        or (
            qk_low in ("page", "tab")
            and (
                qv.lower() in _COOKIE_URL_SAFE_NAV_VALUES
                or _is_safe_cookie_diag_word(qv)
                or (qv.isdigit() and len(qv) <= 4)
            )
            and not _has_suspicious_cookie_diag_content(qv)
        )
    ):
      return False
  return (
      _scrub_text_at_depth(
          inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == inner
  )


def _is_cookie_json_dict_or_list(
    raw_cont: str, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``raw_cont`` parses as a JSON object or array."""
  if in_escaped_json and '\\"' in raw_cont:
    try:
      cand = json.loads('"' + raw_cont + '"')
    except ValueError:
      cand = raw_cont
  else:
    cand = raw_cont
  if not isinstance(cand, str):
    return False
  try:
    parsed = json.loads(cand)
  except (ValueError, RecursionError):
    return False
  return isinstance(parsed, (dict, list))


def _strip_cookie_diag_kv_hws(s: str, *, in_escaped_json: bool) -> str:
  """Strips spaces, tabs, and JSON-escaped ``\\t`` runs from KV ends."""
  s = s.strip()
  if not in_escaped_json:
    return s
  while len(s) >= 2:
    if s.endswith("\\t"):
      s = s[:-2].strip()
      continue
    if s.startswith("\\t"):
      s = s[2:].strip()
      continue
    break
  return s


def _is_safe_cookie_diag_kv_phrase(
    seg: str,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  """Returns True when ``seg`` is a safe diagnostic ``key=val`` phrase."""
  if "=" not in seg or any(c in seg for c in ("\n", "\r", '"', "'")):
    return False
  k, _, v = seg.partition("=")
  k_s = _strip_cookie_diag_kv_hws(k, in_escaped_json=in_escaped_json).lower()
  v_s = _strip_cookie_diag_kv_hws(v, in_escaped_json=in_escaped_json)
  if not k_s or any(c.isspace() for c in k_s):
    return False
  if not v_s:
    return False
  if k_s == "samesite":
    return _is_safe_samesite_rhs(
        v_s, _depth=_depth, _cookie_depth=_cookie_depth
    )
  if k_s not in _COOKIE_DIAG_SAFE_KEYS:
    return False
  if _is_safe_cookie_diag_str(
      v_s, _depth=_depth, _cookie_depth=_cookie_depth
  ) or _is_lower_cookie_diag_str(
      v_s, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return True
  v_words = [w for t in v_s.split() if (w := t.strip(".,!?:()[]{}"))]
  if (
      len(v_words) >= 2
      and not _has_suspicious_cookie_diag_content(v_s)
      and all(
          _is_allowed_cookie_diag_word_in_context(
              v_words[i],
              v_words[i - 1].lower() if i > 0 else "",
              v_words[i + 1].lower() if i + 1 < len(v_words) else "",
              before_toks=v_words[:i],
          )
          for i in range(len(v_words))
      )
      and any(
          _is_safe_cookie_diag_word(w)
          or _CRITICAL_ERROR_MARKERS_RE.fullmatch(w) is not None
          or w.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
          or _COOKIE_DURATION_TOKEN_RE.fullmatch(w) is not None
          for w in v_words
      )
      and (
          _scrub_text_at_depth(
              v_s, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
          )
          == v_s
      )
  ):
    return True
  parts = v_s.split(None, 1)
  if len(parts) != 2:
    return False
  val_tok, tail = parts
  if not (
      _is_safe_cookie_diag_str(
          val_tok, _depth=_depth, _cookie_depth=_cookie_depth
      )
      or _is_lower_cookie_diag_str(
          val_tok, _depth=_depth, _cookie_depth=_cookie_depth
      )
  ):
    return False
  if _has_suspicious_cookie_diag_content(tail):
    return False
  tail_words = [w for t in tail.split() if (w := t.strip(".,!?:()[]{}"))]
  if not tail_words:
    return False
  for i, tw in enumerate(tail_words):
    prev_tw = val_tok.lower() if i == 0 else tail_words[i - 1].lower()
    next_tw = tail_words[i + 1].lower() if i + 1 < len(tail_words) else ""
    if not _is_allowed_cookie_diag_word_in_context(
        tw, prev_tw, next_tw, before_toks=tail_words[:i]
    ):
      return False
  return (
      _scrub_text_at_depth(
          tail, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      == tail
  )


def _is_cookie_diag_container_prose(
    inner: str, *, _depth: int = 0, _cookie_depth: int = 0
) -> bool:
  """Returns True for single-line non-JSON diagnostic prose containers."""
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  if (
      not inner
      or any(ch in inner for ch in ("\n", "\r", '"'))
      or not _has_only_cookie_prose_apostrophes(inner)
      or not any(c.isspace() for c in inner)
  ):
    return False
  segs = [s.strip() for s in re.split(r"[;,]", inner) if s.strip()]
  if not segs:
    return False
  saw_safe_kv = False
  for seg in segs:
    if "=" in seg:
      if not _is_safe_cookie_diag_kv_phrase(
          seg, _depth=_depth, _cookie_depth=_cookie_depth
      ):
        return False
      saw_safe_kv = True
      continue
    if any(ch in seg for ch in ("{", "}", "[", "]")):
      return False
    if ":" in seg:
      if not _is_clean_colon_note(
          seg, _depth=_depth, _cookie_depth=_cookie_depth
      ):
        return False
      continue
    if _has_suspicious_cookie_diag_content(
        seg
    ) or _has_unallowlisted_standalone_cookie_item(seg):
      return False
    if (
        _scrub_text_at_depth(
            seg, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
        )
        != seg
    ):
      return False
  return saw_safe_kv


def _is_secret_bearing_cookie_paren(
    text: str,
    pos: int,
    end_pos: int,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> bool:
  """Returns True when ``(...)`` holds unredacted Cookie secrets or KVs."""
  if (
      pos >= end_pos
      or text[pos] != "("
      or _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return False
  if (
      _scan_cookie_diag_container_end(
          text,
          pos,
          in_escaped_json=in_escaped_json,
          cont_end_fn=lambda p: end_pos if p == pos else None,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          diag_cont_cache=diag_cont_cache,
          line_last_edq=line_last_edq,
          edq_memo=edq_memo,
      )
      is not None
  ):
    return False
  raw = text[pos:end_pos]
  cand = _decode_cookie_container_for_check(raw, esc_quote_mode=in_escaped_json)
  if len(cand) < 2:
    return False
  inner = cand[1:-1]
  if _is_cookie_url_paren(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ) or _is_cookie_diag_container_prose(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return False
  scrub_res = _scrub_cookie_text_once(
      raw[1:-1],
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      esc_quote_mode=in_escaped_json,
      cache=scrubbed_cont_cache,
      cache_key=(pos + 1, end_pos - 1, in_escaped_json),
  )
  if scrub_res is None:
    return True
  dec_inner, scrubbed_dec, _ = scrub_res
  dec_cand = f"({dec_inner})" if dec_inner != inner else cand
  if (
      ("=" in dec_inner or ":" in dec_inner)
      and _has_unredacted_cookie_kv_or_repr(
          dec_cand,
          dec_inner,
          scrubbed_inner=scrubbed_dec,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
      )
  ) or (scrubbed_dec != dec_inner):
    return True
  if "=" not in dec_inner and not _is_cookie_url_paren(
      dec_inner, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    stripped = dec_inner.strip()
    paren_words: list[str] = []
    for chunk in stripped.replace(",", " ").replace(";", " ").split():
      w = chunk.strip(".,!?()[]{}\"':\\")
      if w:
        paren_words.append(w)
        if ":" in w and not w.replace(":", "").isdigit():
          for sub in w.split(":"):
            sub_w = sub.strip(".,!?()[]{}\"'\\")
            if sub_w:
              paren_words.append(sub_w)
    if paren_words and any(
        _is_opaque_or_unclosed_quoted_cookie_tok(
            w, opaque_tok_cache=opaque_tok_cache
        )
        for w in paren_words
    ):
      return True
  return False


def _is_cookie_non_prose_container(
    text: str,
    pos: int,
    end_pos: int,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
) -> bool:
  """Returns True when ``{...}`` or ``[...]`` is not plain prose."""
  if pos >= end_pos or text[pos] not in ("{", "["):
    return False
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
  ):
    return True
  cache_key = (pos, end_pos, in_escaped_json)
  if non_prose_cache is not None and cache_key in non_prose_cache:
    return non_prose_cache[cache_key]

  def _ret(res: bool) -> bool:
    if non_prose_cache is not None:
      non_prose_cache[cache_key] = res
    return res

  raw = text[pos:end_pos]
  candidate = _decode_cookie_container_for_check(
      raw, esc_quote_mode=in_escaped_json
  )
  if len(candidate) < 2:
    return _ret(False)
  inner = candidate[1:-1]
  if candidate[0] == "[" and _is_cookie_url_paren(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return _ret(False)
  if (
      any(c.isspace() for c in inner)
      and _CRITICAL_ERROR_MARKERS_RE.search(inner) is not None
      and not _is_cookie_json_dict_or_list(candidate, in_escaped_json=False)
  ):
    scrub_res = _scrub_cookie_text_once(
        raw[1:-1],
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        esc_quote_mode=in_escaped_json,
        cache=scrubbed_cont_cache,
        cache_key=(pos + 1, end_pos - 1, in_escaped_json),
    )
    if scrub_res is None:
      return _ret(True)
    dec_inner, scrubbed_dec, _ = scrub_res
    if not _has_unredacted_cookie_kv_or_repr(
        candidate,
        inner,
        scrubbed_inner=(scrubbed_dec if dec_inner == inner else None),
        _depth=_depth,
        _cookie_depth=_cookie_depth,
    ) and (
        (scrubbed_dec == dec_inner)
        if dec_inner == inner
        else (
            _scrub_text_at_depth(
                inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
            )
            == inner
        )
    ):
      return _ret(False)
  if (
      candidate[0] == "["
      and not any(c in inner for c in ('"', "'", "=", "{", "["))
      and _is_clean_colon_note(
          inner, _depth=_depth, _cookie_depth=_cookie_depth
      )
  ):
    return _ret(False)
  if candidate[0] == "[":
    try:
      parsed_list = json.loads(candidate)
    except (ValueError, RecursionError):
      parsed_list = None
    if (
        isinstance(parsed_list, list)
        and parsed_list
        and all(
            isinstance(el, str)
            and any(c.isspace() for c in el.strip())
            and not any(ch in el for ch in ("=", "\n", "\r"))
            and not _has_suspicious_cookie_diag_content(el)
            and _scrub_text_at_depth(
                el, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
            )
            == el
            for el in parsed_list
        )
    ):
      return _ret(False)
  if candidate[0] == "{" and ("\\" in inner or any(c.isspace() for c in inner)):
    try:
      parsed_dict = json.loads(
          candidate,
          object_pairs_hook=lambda pairs: (_PROSE_JSON_OBJ_TAG, pairs),
      )
    except (ValueError, RecursionError):
      parsed_dict = None
    if (
        isinstance(parsed_dict, tuple)
        and len(parsed_dict) == 2
        and parsed_dict[0] is _PROSE_JSON_OBJ_TAG
        and bool(parsed_dict[1])
    ):
      saw_prose_str = False

      def _is_clean_prose_json(
          obj: Any, depth: int = 0, key_low: str = ""
      ) -> bool:
        nonlocal saw_prose_str
        if depth > 4:
          return False
        if obj is None or isinstance(obj, bool):
          return True
        if isinstance(obj, (int, float)):
          return obj == obj and abs(obj) <= 1_000_000_000
        if isinstance(obj, str):
          if _is_clean_cookie_prose_str(
              obj, _depth=_depth, _cookie_depth=_cookie_depth
          ):
            saw_prose_str = True
            return True
          if key_low in _COOKIE_DIAG_SAFE_KEYS and (
              _is_safe_cookie_diag_str(
                  obj, _depth=_depth, _cookie_depth=_cookie_depth
              )
              or _is_lower_cookie_diag_str(
                  obj, _depth=_depth, _cookie_depth=_cookie_depth
              )
          ):
            return True
          return False
        if isinstance(obj, list):
          return bool(obj) and all(
              _is_clean_prose_json(item, depth + 1) for item in obj
          )
        if (
            isinstance(obj, tuple)
            and len(obj) == 2
            and obj[0] is _PROSE_JSON_OBJ_TAG
        ):
          pairs = obj[1]
          if not pairs:
            return False
          for k, v in pairs:
            if not isinstance(k, str):
              return False
            base_k = (
                re.sub(r"#(?:[2-9]|[1-9]\d+)$", "", k)
                if re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_.-]*#(?:[2-9]|[1-9]\d+)", k
                )
                else k
            )
            if (
                is_sensitive_key(k)
                or is_sensitive_key(base_k)
                or _has_suspicious_cookie_diag_content(base_k)
                or not _is_clean_prose_json(v, depth + 1, base_k.lower())
            ):
              return False
          return True
        return False

      if _is_clean_prose_json(parsed_dict) and saw_prose_str:
        return _ret(False)
  if _is_cookie_diag_container_prose(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return _ret(False)
  return _ret(
      not (
          any(c.isspace() for c in inner)
          and not any(c in inner for c in ("=", ":", '"'))
          and _has_only_cookie_prose_apostrophes(inner)
          and not _has_suspicious_cookie_diag_content(inner)
          and not _has_unallowlisted_standalone_cookie_item(inner)
      )
  )


_COOKIE_OPAQUE_SNAKE_PARTS = frozenset(
    {
        "auth",
        "cert",
        "certs",
        "code",
        "codes",
        "cred",
        "creds",
        "csrf",
        "hash",
        "hashes",
        "hmac",
        "jwts",
        "keys",
        "nonce",
        "nonces",
        "oauth",
        "otps",
        "pass",
        "pins",
        "priv",
        "pwds",
        "salt",
        "salts",
        "secs",
        "seed",
        "seeds",
        "sess",
        "sids",
        "sign",
        "ssns",
        "toks",
        "uids",
        "user",
        "users",
        "usrs",
        "vals",
    }
)
_COOKIE_PROSE_SNAKE_RE = re.compile(r"([a-z]{4,15})_([a-z]{4,15})")
_ASCII_VOWELS = frozenset("aeiouy")


def _is_ordinary_lowercase_word(word: str) -> bool:
  """Returns True when ``word`` has both vowel and consonant characters."""
  return any(c in _ASCII_VOWELS for c in word) and any(
      c not in _ASCII_VOWELS for c in word
  )


def _is_opaque_nameless_cookie_token(
    tok: str, *, opaque_tok_cache: dict[str, bool] | None = None
) -> bool:
  """Returns True when a bare token looks like an opaque nameless cookie."""
  if opaque_tok_cache is not None and tok in opaque_tok_cache:
    return opaque_tok_cache[tok]

  def _ret(res: bool) -> bool:
    if opaque_tok_cache is not None:
      opaque_tok_cache[tok] = res
    return res

  if (
      not tok
      or tok[0] in ('"', "'", "\\")
      or "=" in tok
      or ":" in tok
      or any(c.isspace() for c in tok)
  ):
    return _ret(False)
  low = tok.lower()
  if (
      _CRITICAL_ERROR_MARKERS_RE.fullmatch(tok) is not None
      or _is_safe_cookie_diag_word(tok)
      or low in _COOKIE_DIAG_SAFE_WORDS
      or low in _COOKIE_DIAG_PROSE_STOPWORDS
      or low in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or low in _COOKIE_DIAG_LABEL_WORDS
      or low in _COOKIE_DIAG_LABEL_INDEX_WORDS
      or low in _SET_COOKIE_BOOL_ATTRS
  ):
    return _ret(False)
  if is_sensitive_key(tok):
    return _ret(True)
  if low not in ("cookies", "sessions"):
    m_stem = _COOKIE_DIAG_SENSITIVE_STEMS_RE.search(low)
    if m_stem is not None and len(low) > len(m_stem.group(0)):
      return _ret(True)
  if len(tok) <= 19 and tok.isascii() and tok.isalpha() and tok.islower():
    return _ret(False)
  m_snake = _COOKIE_PROSE_SNAKE_RE.fullmatch(tok)
  if m_snake is not None:
    p1, p2 = m_snake.group(1), m_snake.group(2)
    is_diag_code_pair = p2 in ("code", "codes") and (
        p1 in _COOKIE_SAFE_DIAG_CODE_PREFIXES
        or p1 in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
    )
    has_opaque_part = not is_diag_code_pair and (
        p1 in _COOKIE_OPAQUE_SNAKE_PARTS or p2 in _COOKIE_OPAQUE_SNAKE_PARTS
    )
    if (
        not has_opaque_part
        and p1 not in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
        and p2 not in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
        and not is_sensitive_key(p1)
        and not is_sensitive_key(p2)
        and _is_ordinary_lowercase_word(p1)
        and _is_ordinary_lowercase_word(p2)
    ):
      return _ret(False)
    return _ret(True)
  if len(tok) >= 20:
    return _ret(True)
  if _COOKIE_VERSION_NUM_RE.fullmatch(tok) is not None:
    return _ret(False)
  has_digit = False
  has_upper = False
  has_lower = False
  has_alpha = False
  has_sym = False
  for ch in tok:
    if ch.isdigit():
      has_digit = True
    elif ch.isalpha():
      has_alpha = True
      if ch.isupper():
        has_upper = True
      elif ch.islower():
        has_lower = True
    elif ch in "%+/~.-_":
      has_sym = True
  if has_digit and has_alpha:
    return _ret(True)
  if has_digit and len(tok) >= 5 and tok.isdigit():
    return _ret(True)
  if has_sym:
    return _ret(True)
  if has_upper and has_lower:
    return _ret(True)
  return _ret(False)


def _is_single_unclosed_quoted_cookie_tok(tok: str) -> bool:
  """Returns True when ``tok`` is an unclosed single-token non-diag quote."""
  if not tok:
    return False
  lbs = _odd_escaped_dq_lead_bs(tok, 0)
  if lbs > 0:
    body = tok[lbs + 1 :]
  elif tok[0] in ('"', "'"):
    body = tok[1:]
  else:
    return False
  if not body or any(
      c.isspace() or c in ('"', "'", "\\", "=", ":") for c in body
  ):
    return False
  low = body.lower()
  if (
      _CRITICAL_ERROR_MARKERS_RE.fullmatch(body) is not None
      or _is_safe_cookie_diag_word(body)
      or low in _SAFE_AUTH_STATUS_VALUES
      or low in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or low in _COOKIE_DIAG_SAFE_WORDS
      or low in _COOKIE_DIAG_PROSE_STOPWORDS
      or low in _COOKIE_DIAG_LABEL_WORDS
      or low in _COOKIE_DIAG_LABEL_INDEX_WORDS
      or low in _SET_COOKIE_BOOL_ATTRS
  ):
    return False
  return True


def _is_opaque_or_unclosed_quoted_cookie_tok(
    tok: str, *, opaque_tok_cache: dict[str, bool] | None = None
) -> bool:
  """Returns True for an opaque token or single-token unclosed quote."""
  return _is_opaque_nameless_cookie_token(
      tok, opaque_tok_cache=opaque_tok_cache
  ) or _is_single_unclosed_quoted_cookie_tok(tok)


_COOKIE_PROSE_TITLE_WORD_RE = re.compile(r"^[A-Z][a-z]{1,18}$")


def _is_clean_semi_eol_quote_inner(
    inner: str,
    *,
    require_lower_prose: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> bool:
  """Returns True when an extracted cookie quote interior is clean prose."""
  if (
      len(inner) > 64
      or any(c in ('"', "\\", "=", "{", "[", "(", ";") for c in inner)
      or ("'" in inner and not _has_only_cookie_prose_apostrophes(inner))
      or is_sensitive_key(inner, is_container=False)
      or _has_suspicious_cookie_diag_content(inner)
  ):
    return False
  if _is_safe_cookie_diag_str(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ) or _is_lower_cookie_diag_str(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return True
  if ":" in inner:
    return False
  if not require_lower_prose and (
      _COOKIE_PROSE_TITLE_WORD_RE.fullmatch(inner) is not None
  ):
    return True
  if _is_opaque_nameless_cookie_token(inner, opaque_tok_cache=opaque_tok_cache):
    return False
  words = [
      w
      for chunk in inner.replace(",", " ").replace(";", " ").split()
      if (w := chunk.strip(".,!?()[]{}\"'"))
  ]
  if require_lower_prose and (
      not words
      or not all(
          w.isascii() and w.isalpha() and (w.islower() or w == "I")
          for w in words
      )
  ):
    return False
  return all(
      not _is_opaque_or_unclosed_quoted_cookie_tok(
          w, opaque_tok_cache=opaque_tok_cache
      )
      and not _is_opaque_nameless_cookie_token(
          w, opaque_tok_cache=opaque_tok_cache
      )
      and not is_sensitive_key(w, is_container=False)
      for w in words
  )


def _is_semi_eol_closed_secret_quote_seg(
    tok: str,
    end_q: int,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> bool:
  """True when closed-quote + trailing at EOL is not clean prose."""
  inner = _extract_quoted_cookie_inner(tok, 0, end_q)
  if inner is None:
    return True
  inner_ok = _is_clean_semi_eol_quote_inner(
      inner,
      require_lower_prose=False,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      opaque_tok_cache=opaque_tok_cache,
  )
  after_bs = _skip_cookie_benign_bs_runs(
      tok, end_q, in_escaped_json=in_escaped_json
  )
  if after_bs >= len(tok):
    if not inner_ok:
      return True
    return (
        _scrub_text_at_depth(
            tok, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
        )
        != tok
    )
  has_gap = tok[after_bs].isspace() or any(
      c.isspace() for c in tok[end_q:after_bs]
  )
  tail = tok[after_bs:].strip()
  if not tail or not inner_ok:
    return True
  if not has_gap and all(c in ".!?" for c in tail):
    return (
        _scrub_text_at_depth(
            tok, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
        )
        != tok
    )
  if not has_gap:
    return True
  if any(
      c in ("=", ":", "{", "[", "(") for c in tail
  ) or _has_suspicious_cookie_diag_content(tail):
    return True
  if any(c in ('"', "'", "\\") for c in tail):
    pos_t = 0
    len_t = len(tail)
    while pos_t < len_t:
      while pos_t < len_t and (tail[pos_t].isspace() or tail[pos_t] in ",;.!?"):
        pos_t += 1
      if pos_t >= len_t:
        break
      if tail[pos_t] in ('"', "'") or _odd_escaped_dq_lead_bs(tail, pos_t) > 0:
        tq_end = _scan_cookie_quoted_token_end(
            tail, pos_t, in_escaped_json=in_escaped_json
        )
        if tq_end is None:
          return True
        tq_inner = _extract_quoted_cookie_inner(tail, pos_t, tq_end)
        if not tq_inner or not _is_clean_semi_eol_quote_inner(
            tq_inner,
            require_lower_prose=True,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            opaque_tok_cache=opaque_tok_cache,
        ):
          return True
        pos_t = tq_end
      else:
        tok_e = pos_t
        while tok_e < len_t and not (
            tail[tok_e].isspace() or tail[tok_e] in ('"', "'", "\\")
        ):
          tok_e += 1
        if tok_e <= pos_t:
          return True
        w = tail[pos_t:tok_e].strip(".,!?()[]{}")
        if w and (
            _is_opaque_nameless_cookie_token(
                w, opaque_tok_cache=opaque_tok_cache
            )
            or is_sensitive_key(w, is_container=False)
        ):
          return True
        pos_t = tok_e
  else:
    for chunk in tail.replace(",", " ").replace(";", " ").split():
      w = chunk.strip(".,!?()[]{}\"'")
      if w and (
          _is_opaque_nameless_cookie_token(w, opaque_tok_cache=opaque_tok_cache)
          or is_sensitive_key(w, is_container=False)
      ):
        return True
  return (
      _scrub_text_at_depth(
          tok, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      != tok
  )


def _is_semi_eol_unclosed_quoted_cookie_seg(
    tok: str,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> bool:
  """True for an unclosed or trailing-secret quoted seg at EOL."""
  if _is_single_unclosed_quoted_cookie_tok(tok):
    return True
  if not tok:
    return False
  lbs = _odd_escaped_dq_lead_bs(tok, 0)
  if lbs > 0:
    end_q = _scan_same_line_escaped_dq_end(tok, lbs - 1, lead_bs=lbs)[0]
    if end_q is not None:
      return _is_semi_eol_closed_secret_quote_seg(
          tok,
          end_q,
          in_escaped_json=in_escaped_json,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          opaque_tok_cache=opaque_tok_cache,
      )
    body = tok[lbs + 1 :].strip()
  elif tok[0] in ('"', "'"):
    end_q = _scan_same_line_quote_end(tok, 0, in_escaped_json=in_escaped_json)
    if end_q is not None:
      return _is_semi_eol_closed_secret_quote_seg(
          tok,
          end_q,
          in_escaped_json=in_escaped_json,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          opaque_tok_cache=opaque_tok_cache,
      )
    body = tok[1:].strip()
  else:
    return False
  if not body or any(c in ("\r", "\n") for c in body):
    return False
  if len(tok) > 256 or "=" in body:
    return True
  if any(c in ('"', "\\", ":") for c in body):
    return True
  if "'" in body and not _has_only_cookie_prose_apostrophes(body):
    return True
  if _is_safe_cookie_diag_str(
      body, _depth=_depth, _cookie_depth=_cookie_depth
  ) or _is_lower_cookie_diag_str(
      body, _depth=_depth, _cookie_depth=_cookie_depth
  ):
    return False
  words = [w for t in body.split() if (w := t.strip(".,!?()[]{}"))]
  if (
      len(words) >= 2
      and not _has_suspicious_cookie_diag_content(body)
      and all(
          _is_allowed_cookie_diag_word_in_context(
              words[i],
              words[i - 1].lower() if i > 0 else "",
              words[i + 1].lower() if i + 1 < len(words) else "",
              before_toks=words[:i],
          )
          for i in range(len(words))
      )
      and any(
          _is_safe_cookie_diag_word(w)
          or w.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
          or w.lower() in _COOKIE_MID_DIAG_EXTRA_WORDS
          or _COOKIE_DURATION_TOKEN_RE.fullmatch(w) is not None
          for w in words
      )
  ):
    return False
  return True


def _opens_nested_quoted_cookie_hdr_at(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``pos`` starts a nested quoted Cookie header key."""
  n = len(text)
  if pos < 0 or pos >= n:
    return False
  lead_bs = _odd_escaped_dq_lead_bs(text, pos)
  decoded_key: str | None = None
  end_q: int | None = None
  if lead_bs > 0:
    edq_start = pos + lead_bs - 1
    end_tok, _, close_start = _scan_same_line_escaped_dq_end(
        text, edq_start, lead_bs=lead_bs
    )
    if end_tok is None or close_start <= edq_start + 1:
      return False
    end_q = end_tok
    decoded_key = _decode_escaped_quoted_kv_key(
        text[edq_start + 2 : close_start]
    )
  elif text[pos] in ('"', "'"):
    end_q = _scan_same_line_quote_end(
        text, pos, in_escaped_json=in_escaped_json
    )
    if end_q is None or end_q - pos < 2:
      return False
    inner = text[pos + 1 : end_q - 1]
    decoded_key = (
        _decode_quoted_kv_key(text[pos:end_q]) if text[pos] == '"' else inner
    )
  else:
    return False
  if decoded_key is None or end_q is None:
    return False
  conn_m = _QUOTED_STRUCTURAL_CONN_RE.match(
      text, end_q
  ) or _QUOTED_CONN_RE.match(text, end_q)
  if conn_m is None or not conn_m.group(0).rstrip().endswith(":"):
    return False
  return _is_cookie_header_key_norm(_normalize_key_name(decoded_key))


CookieMidSegCacheKey = tuple[int, bool, bool, bool, bool, int, int]
CookieMidSegCache = dict[CookieMidSegCacheKey, tuple[str, int] | None]
CookieChainCacheKey = tuple[
    int, str, bool, bool, bool, bool, bool, bool, bool, bool, int, int
]
CookieChainCache = dict[CookieChainCacheKey, bool]
_MID_SEG_SPECIAL_CHARS = frozenset(";,)]}\r\n\\'\"{[(")


def _scan_cookie_mid_segment(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    from_semi: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    mid_seg_cache: CookieMidSegCache | None = None,
    edq_memo: CookieEdqMemo | None = None,
    line_last_edq: int | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> tuple[str, int] | None:
  """Scans one mid-header cookie segment as ``DIAG`` or ``REDACT``."""
  cache_key: CookieMidSegCacheKey = (
      pos,
      in_escaped_json,
      has_unclosed_sq,
      has_unclosed_dq,
      from_semi,
      _depth,
      _cookie_depth,
  )
  if mid_seg_cache is not None and cache_key in mid_seg_cache:
    return mid_seg_cache[cache_key]

  def _ret(res: tuple[str, int] | None) -> tuple[str, int] | None:
    if mid_seg_cache is not None:
      mid_seg_cache[cache_key] = res
    return res

  n = len(text)
  if (
      pos >= n
      or text[pos].isspace()
      or (in_escaped_json and text[pos] == '"')
      or _is_cookie_header_end(text, pos, in_escaped_json=in_escaped_json)
  ):
    return _ret(None)
  if text[pos] == "=":
    nxt = pos + 1
    if (
        nxt >= n
        or text[nxt] in (";", ",", ")", "]", "}", "\r", "\n")
        or (in_escaped_json and text[nxt] == '"')
        or _is_cookie_header_end(text, nxt, in_escaped_json=in_escaped_json)
    ):
      return _ret(("REDACT", nxt))
    k = _skip_cookie_hws(text, nxt, in_escaped_json=in_escaped_json)
    if k > nxt:
      if (
          k >= n
          or text[k] in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and text[k] == '"')
          or _is_cookie_header_end(text, k, in_escaped_json=in_escaped_json)
      ):
        return _ret(("REDACT", nxt))
      nxt = k
    if text[nxt] in ('"', "'") or _odd_escaped_dq_lead_bs(text, nxt) > 0:
      q_end = _scan_cookie_quoted_token_end(
          text,
          nxt,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
      )
      if q_end is not None:
        return _ret(("REDACT", q_end))
    v_end = nxt
    while v_end < n:
      ch = text[v_end]
      if ch.isspace() or ch in (";", ",", ")", "]", "}", '"', "'"):
        break
      if ch == "\\":
        bs_end = v_end
        while bs_end < n and text[bs_end] == "\\":
          bs_end += 1
        if (bs_end - v_end) % 2 == 1 and bs_end < n:
          esc_ch = text[bs_end]
          if esc_ch in ("r", "n", "t") or (in_escaped_json and esc_ch == '"'):
            break
        bs_after = _skip_cookie_benign_bs_runs(
            text, v_end, in_escaped_json=in_escaped_json
        )
        if bs_after > v_end and (
            bs_after >= n
            or text[bs_after] in (";", ",", ")", "]", "}", "\r", "\n")
            or _is_cookie_header_end(
                text, bs_after, in_escaped_json=in_escaped_json
            )
        ):
          break
        v_end = bs_end
        continue
      v_end += 1
    if v_end > nxt:
      return _ret(("REDACT", v_end))
    bs_after = _skip_cookie_benign_bs_runs(
        text, nxt, in_escaped_json=in_escaped_json
    )
    if _is_cookie_header_end(
        text, bs_after, in_escaped_json=in_escaped_json
    ) or (bs_after < n and text[bs_after] in (";", ",", ")", "]", "}")):
      return _ret(("REDACT", nxt))
    return _ret(None)
  if text[pos] in "{[(":
    return _ret(None)
  if _is_nested_cookie_hdr_at(text, pos):
    return _ret(None)
  lead_q_end: int | None = None
  lead_bs_pos = _odd_escaped_dq_lead_bs(text, pos)
  if lead_bs_pos > 0 or text[pos] in ('"', "'"):
    if _opens_nested_quoted_cookie_hdr_at(
        text, pos, in_escaped_json=in_escaped_json
    ):
      return _ret(None)
    if not from_semi:
      if lead_bs_pos > 0 and _quote_opens_kv_at(
          text,
          pos + lead_bs_pos - 1,
          escaped_dq=True,
          allow_semicolon_key=True,
          allow_eq_connector=False,
      ):
        return _ret(None)
      if lead_bs_pos == 0 and _quote_opens_kv_at(
          text,
          pos,
          escaped_dq=False,
          allow_semicolon_key=True,
          allow_eq_connector=False,
      ):
        return _ret(None)
    lead_q_end = _scan_cookie_quoted_token_end(
        text,
        pos,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        ignore_kv_colon=True,
    )
    if lead_q_end is not None:
      after_q = _skip_cookie_hws(
          text, lead_q_end, in_escaped_json=in_escaped_json
      )
      after_q_bs = _skip_cookie_benign_bs_runs(
          text, after_q, in_escaped_json=in_escaped_json
      )
      if (
          after_q >= n
          or text[after_q] in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and text[after_q] == '"')
          or _is_cookie_header_end(
              text, after_q, in_escaped_json=in_escaped_json
          )
          or _starts_cookie_ws_eq_pair(
              text, after_q, in_escaped_json=in_escaped_json
          )
          or _starts_nonempty_nameless_cookie_eq(
              text, after_q, in_escaped_json=in_escaped_json
          )
          or (
              after_q_bs > after_q
              and (
                  after_q_bs >= n
                  or text[after_q_bs] in (";", ",", ")", "]", "}", "\r", "\n")
                  or _is_cookie_header_end(
                      text, after_q_bs, in_escaped_json=in_escaped_json
                  )
                  or _starts_cookie_ws_eq_pair(
                      text, after_q_bs, in_escaped_json=in_escaped_json
                  )
                  or _starts_nonempty_nameless_cookie_eq(
                      text, after_q_bs, in_escaped_json=in_escaped_json
                  )
              )
          )
      ):
        if (
            from_semi
            and (
                after_q >= n
                or (
                    text[after_q] != ";"
                    and _is_cookie_header_end(
                        text, after_q, in_escaped_json=in_escaped_json
                    )
                )
                or (
                    after_q_bs > after_q
                    and (
                        after_q_bs >= n
                        or (
                            text[after_q_bs] != ";"
                            and _is_cookie_header_end(
                                text,
                                after_q_bs,
                                in_escaped_json=in_escaped_json,
                            )
                        )
                    )
                )
            )
            and _is_semi_eol_closed_secret_quote_seg(
                text[pos:lead_q_end],
                lead_q_end - pos,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                opaque_tok_cache=opaque_tok_cache,
            )
        ):
          return _ret(("REDACT", lead_q_end))
        return _ret(None)
  elif text[pos] == "\\":
    bs_pos = _skip_cookie_benign_bs_runs(
        text, pos, in_escaped_json=in_escaped_json
    )
    if bs_pos > pos and bs_pos < n and text[bs_pos] in "{[(\"'":
      return _ret(None)
  apos_limit = min(n, pos + 256)
  if lead_q_end is not None:
    cur = lead_q_end
    trimmed_end = lead_q_end
    has_non_diag_syntax = True
  else:
    cur = pos
    trimmed_end = pos
    has_non_diag_syntax = False
  nested_budget = [1024]
  special_chars = _MID_SEG_SPECIAL_CHARS
  while cur < n:
    ch = text[cur]
    if ch in (";", ",", ")", "]", "}", "\r", "\n") or (
        in_escaped_json and ch == '"'
    ):
      break
    if ch == "\\":
      bs_after = _skip_cookie_benign_bs_runs(
          text, cur, in_escaped_json=in_escaped_json
      )
      if bs_after > cur and (
          bs_after >= n
          or text[bs_after] in (";", ",", ")", "]", "}", "\r", "\n")
          or _is_cookie_header_end(
              text, bs_after, in_escaped_json=in_escaped_json
          )
      ):
        break
      bs_end = cur
      while bs_end < n and text[bs_end] == "\\":
        bs_end += 1
      if (bs_end - cur) % 2 == 1 and bs_end < n:
        esc_ch = text[bs_end]
        if esc_ch in ("r", "n"):
          break
        if esc_ch == '"':
          has_non_diag_syntax = True
          if in_escaped_json and bs_end - cur == 1 and nested_budget[0] > 0:
            q_end = _scan_cookie_quoted_token_end(
                text,
                cur,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                ignore_kv_colon=True,
            )
            if q_end is not None:
              trimmed_end = q_end
              cur = q_end
              continue
            nested_budget[0] = 0
          trimmed_end = bs_end + 1
          cur = bs_end + 1
          continue
      has_non_diag_syntax = True
      trimmed_end = bs_end
      cur = bs_end
      continue
    if ch == "'":
      if (
          not has_non_diag_syntax
          and cur < pos + 256
          and _is_cookie_apostrophe(text, cur, pos, apos_limit, closing=False)
      ):
        trimmed_end = cur + 1
        cur += 1
        continue
      has_non_diag_syntax = True
      if nested_budget[0] > 0:
        q_end = _scan_cookie_quoted_token_end(
            text,
            cur,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            ignore_kv_colon=True,
        )
        if q_end is not None:
          trimmed_end = q_end
          cur = q_end
          continue
        nested_budget[0] = 0
      trimmed_end = cur + 1
      cur += 1
      continue
    if ch == '"':
      has_non_diag_syntax = True
      if nested_budget[0] > 0:
        q_end = _scan_cookie_quoted_token_end(
            text,
            cur,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            ignore_kv_colon=True,
        )
        if q_end is not None:
          trimmed_end = q_end
          cur = q_end
          continue
        nested_budget[0] = 0
      trimmed_end = cur + 1
      cur += 1
      continue
    if ch in ("{", "["):
      has_non_diag_syntax = True
      if nested_budget[0] > 0:
        c_end, _, _ = _find_cookie_diag_container_end(
            text,
            cur,
            max_len=1024,
            esc_quote_mode=in_escaped_json,
            failed_budget=nested_budget,
            line_last_edq=line_last_edq,
            edq_memo=edq_memo,
        )
        if c_end is not None:
          trimmed_end = c_end
          cur = c_end
          continue
      trimmed_end = cur + 1
      cur += 1
      continue
    if ch == "(":
      if nested_budget[0] > 0:
        c_end, _, _ = _find_cookie_diag_container_end(
            text,
            cur,
            max_len=512,
            esc_quote_mode=in_escaped_json,
            failed_budget=nested_budget,
            line_last_edq=line_last_edq,
            edq_memo=edq_memo,
        )
        if c_end is not None:
          if c_end > pos + 256:
            has_non_diag_syntax = True
          trimmed_end = c_end
          cur = c_end
          continue
      has_non_diag_syntax = True
      trimmed_end = cur + 1
      cur += 1
      continue
    if (
        cur > pos
        and ch in ("c", "C", "s", "S")
        and _is_nested_cookie_hdr_at(text, cur)
    ):
      return _ret(None)
    if not ch.isspace():
      trimmed_end = cur + 1
    cur += 1
    while cur < n:
      c2 = text[cur]
      if c2 in special_chars:
        break
      if c2 in ("c", "C", "s", "S") and _is_nested_cookie_hdr_at(text, cur):
        return _ret(None)
      if not c2.isspace():
        trimmed_end = cur + 1
      cur += 1
    if cur > pos + 256:
      has_non_diag_syntax = True
  if trimmed_end <= pos:
    return _ret(None)
  seg = text[pos:trimmed_end].strip()
  if not seg:
    return _ret(None)
  if has_non_diag_syntax or len(seg) > 128:
    return _ret(("REDACT", trimmed_end))
  if "=" in seg:
    if (
        _depth < _MAX_EMBEDDED_JSON_DEPTH
        and _cookie_depth < _MAX_COOKIE_CONT_DEPTH
        and _is_safe_cookie_diag_kv_phrase(
            seg,
            in_escaped_json=in_escaped_json,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
        )
    ):
      return _ret(("DIAG", trimmed_end))
    return _ret(("REDACT", trimmed_end))
  if not any(c.isspace() for c in seg) and ":" not in seg and "(" not in seg:
    if (
        _CRITICAL_ERROR_MARKERS_RE.fullmatch(seg) is not None
        or seg.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
        or _is_safe_cookie_diag_str(
            seg, _depth=_depth, _cookie_depth=_cookie_depth
        )
    ):
      return _ret(("DIAG", trimmed_end))
    return _ret(("REDACT", trimmed_end))
  if (
      _depth >= _MAX_EMBEDDED_JSON_DEPTH
      or _cookie_depth >= _MAX_COOKIE_CONT_DEPTH
      or not _has_only_cookie_prose_apostrophes(seg)
      or _has_suspicious_cookie_diag_content(seg)
      or _scrub_text_at_depth(
          seg, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
      )
      != seg
  ):
    return _ret(("REDACT", trimmed_end))
  if "(" in seg:
    p_depth = 0
    p_start = -1
    for idx_c, ch in enumerate(seg):
      if ch == "(":
        if p_depth == 0:
          p_start = idx_c
        p_depth += 1
      elif ch == ")":
        if p_depth <= 0:
          return _ret(("REDACT", trimmed_end))
        p_depth -= 1
        if p_depth == 0:
          inner = seg[p_start + 1 : idx_c].strip()
          inner_words = [
              w for t in inner.split() if (w := t.strip('.,!?:()[]{}"'))
          ]
          if not (
              _is_safe_cookie_diag_str(
                  inner, _depth=_depth, _cookie_depth=_cookie_depth
              )
              or _is_lower_cookie_diag_str(
                  inner, _depth=_depth, _cookie_depth=_cookie_depth
              )
              or _is_clean_cookie_prose_str(inner)
              or _is_cookie_url_paren(inner)
              or _is_cookie_url_paren(seg[p_start : idx_c + 1])
              or (
                  inner_words
                  and all(
                      _is_allowed_cookie_diag_word_in_context(
                          inner_words[i],
                          inner_words[i - 1].lower() if i > 0 else "",
                          inner_words[i + 1].lower()
                          if i + 1 < len(inner_words)
                          else "",
                          before_toks=inner_words[:i],
                      )
                      for i in range(len(inner_words))
                  )
              )
          ):
            return _ret(("REDACT", trimmed_end))
    if p_depth != 0:
      return _ret(("REDACT", trimmed_end))
  if (
      _is_safe_cookie_diag_str(seg, _depth=_depth, _cookie_depth=_cookie_depth)
      or _is_lower_cookie_diag_str(
          seg, _depth=_depth, _cookie_depth=_cookie_depth
      )
      or _is_clean_colon_note(seg, _depth=_depth, _cookie_depth=_cookie_depth)
  ):
    return _ret(("DIAG", trimmed_end))
  words = [w for t in seg.split() if (w := t.strip('.,!?:()[]{}"'))]
  if len(words) >= 2:
    colon_ok = (":" not in seg) or (
        words[0].lower() in _COOKIE_DIAG_LABEL_WORDS
        or _CRITICAL_ERROR_MARKERS_RE.fullmatch(words[0]) is not None
    )
    all_ok = all(
        _is_allowed_cookie_diag_word_in_context(
            words[i],
            words[i - 1].lower() if i > 0 else "",
            words[i + 1].lower() if i + 1 < len(words) else "",
            before_toks=words[:i],
        )
        for i in range(len(words))
    )
    has_anchor = any(
        _is_safe_cookie_diag_word(w)
        or w.lower() in _COOKIE_DIAG_LABEL_WORDS
        or _CRITICAL_ERROR_MARKERS_RE.fullmatch(w) is not None
        or w.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
        or w.lower() in _COOKIE_TECH_4DIGIT_PREV_WORDS
        or w.lower() in _COOKIE_TECH_4DIGIT_NEXT_UNITS
        or w.lower() in _COOKIE_MID_DIAG_EXTRA_WORDS
        or (w.isdigit() and len(w) == 4)
        or _COOKIE_DURATION_TOKEN_RE.fullmatch(w) is not None
        or _COOKIE_CLOUD_REGION_RE.fullmatch(w) is not None
        or w.lower() in ("doc", "docs")
        for w in words
    )
    if colon_ok and all_ok and has_anchor:
      return _ret(("DIAG", trimmed_end))
  return _ret(("REDACT", trimmed_end))


def _scan_cookie_diag_kv_phrase_end(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> int | None:
  """Scans a safe ``key=val`` diagnostic attribute or short phrase."""
  direct_end = _scan_cookie_diag_kv_end(
      text, pos, in_escaped_json=in_escaped_json
  )
  if direct_end is not None:
    return direct_end
  n = len(text)
  m = _COOKIE_NAME_SCAN_RE.match(text, pos)
  if m is None:
    return None
  eq_p = _skip_cookie_hws(
      text, m.end(), in_escaped_json=in_escaped_json, allow_eq_ls=True
  )
  if eq_p >= n or text[eq_p] != "=":
    return None
  k_low = m.group(0).lower()
  if k_low not in _COOKIE_DIAG_SAFE_KEYS and k_low != "samesite":
    return None
  limit = min(n, pos + 128)
  cur = _skip_cookie_hws(
      text, eq_p + 1, in_escaped_json=in_escaped_json, allow_eq_ls=True
  )
  trimmed_end = cur
  while cur < limit:
    ch = text[cur]
    if ch in (";", ",", ")", "]", "}", "\r", "\n", '"', "'"):
      break
    if ch == "\\":
      bs_after = _skip_cookie_benign_bs_runs(
          text, cur, in_escaped_json=in_escaped_json
      )
      if bs_after > cur and (
          bs_after >= n
          or text[bs_after] in (";", ",", ")", "]", "}", "\r", "\n")
          or _is_cookie_header_end(
              text, bs_after, in_escaped_json=in_escaped_json
          )
      ):
        break
      break
    if not ch.isspace():
      trimmed_end = cur + 1
    cur += 1
  if cur < n and text[cur] not in (
      ";",
      ",",
      ")",
      "]",
      "}",
      "\r",
      "\n",
      '"',
      "\\",
      " ",
      "\t",
  ):
    return None
  if _is_safe_cookie_diag_kv_phrase(
      text[pos:trimmed_end],
      in_escaped_json=in_escaped_json,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
  ):
    return trimmed_end
  return None


def _starts_cookie_ws_eq_pair(
    text: str, idx: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``idx`` begins ``name=val`` or ``name = val``."""
  if _starts_cookie_eq_pair(text, idx):
    return True
  n = len(text)
  k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
  if k <= idx or k >= n:
    return False
  eq_p = _skip_cookie_hws(
      text, k, in_escaped_json=in_escaped_json, allow_eq_ls=True
  )
  return eq_p > k and eq_p < n and text[eq_p] == "="


def _is_safe_leading_ws_eq_status_word(tok: str) -> bool:
  """Returns True when unquoted ``tok`` is a safe status/diagnostic word."""
  if (
      not tok
      or is_sensitive_key(tok)
      or _is_single_suspicious_cookie_diag_word(tok)
      or _has_suspicious_cookie_diag_content(tok)
  ):
    return False
  low = tok.lower()
  return (
      low in _SAFE_AUTH_STATUS_VALUES
      or low in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      or _CRITICAL_ERROR_MARKERS_RE.fullmatch(tok) is not None
      or _is_safe_cookie_diag_error_code(tok)
  )


def _starts_non_status_cookie_ws_eq_pair(
    text: str, idx: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``idx`` begins ``name = val`` with a cookie-like RHS."""
  if _starts_cookie_eq_pair(text, idx):
    return True
  n = len(text)
  k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
  if k <= idx or k >= n:
    return False
  eq_p = _skip_cookie_hws(
      text, k, in_escaped_json=in_escaped_json, allow_eq_ls=True
  )
  if not (eq_p > k and eq_p < n and text[eq_p] == "="):
    return False
  rhs_p = _skip_cookie_hws(
      text, eq_p + 1, in_escaped_json=in_escaped_json, allow_eq_ls=True
  )
  if (
      rhs_p >= n
      or text[rhs_p] in (";", ",", ")", "]", "}", "\r", "\n")
      or (in_escaped_json and text[rhs_p] == '"')
      or _is_cookie_header_end(text, rhs_p, in_escaped_json=in_escaped_json)
  ):
    return False
  if text[rhs_p] in ('"', "'") or _odd_escaped_dq_lead_bs(text, rhs_p) > 0:
    return True
  rhs_end = _scan_cookie_bare_token(
      text, rhs_p, in_escaped_json=in_escaped_json
  )
  if rhs_end <= rhs_p:
    return False
  return not _is_safe_leading_ws_eq_status_word(text[rhs_p:rhs_end])


def _starts_nonempty_nameless_cookie_eq(
    text: str, idx: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``idx`` begins ``=val`` or ``= val`` with a value."""
  n = len(text)
  if idx >= n or text[idx] != "=":
    return False
  rhs = _skip_cookie_hws(text, idx + 1, in_escaped_json=in_escaped_json)
  if (
      rhs >= n
      or text[rhs] in (";", ",", ")", "]", "}", "\r", "\n")
      or (in_escaped_json and text[rhs] == '"')
      or _is_cookie_header_end(text, rhs, in_escaped_json=in_escaped_json)
  ):
    return False
  return True


def _is_valid_after_cookie_quote(
    text: str, q_end: int, *, in_escaped_json: bool = False
) -> bool:
  """Returns True when ``q_end`` is not glued directly to bare chars."""
  n = len(text)
  if q_end >= n:
    return True
  ch = text[q_end]
  if ch.isspace() or ch in (
      ";",
      ",",
      "{",
      "[",
      "(",
      ")",
      "]",
      "}",
      "=",
      "\r",
      "\n",
  ):
    return True
  if in_escaped_json and ch == '"':
    return True
  if _is_cookie_header_end(text, q_end, in_escaped_json=in_escaped_json):
    return True
  if ch in ('"', "'") or _odd_escaped_dq_lead_bs(text, q_end) > 0:
    return True
  bs_after = _skip_cookie_benign_bs_runs(
      text, q_end, in_escaped_json=in_escaped_json
  )
  return bs_after > q_end and (
      bs_after >= n
      or text[bs_after].isspace()
      or text[bs_after]
      in (";", ",", "{", "[", "(", ")", "]", "}", "=", "\r", "\n")
      or _is_cookie_header_end(text, bs_after, in_escaped_json=in_escaped_json)
  )


def _scan_no_sep_opaque_cookie_tok_end(
    text: str,
    idx: int,
    *,
    in_escaped_json: bool = False,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> int | None:
  """Returns token end when ``idx`` starts an O(1) opaque ``no_sep`` token."""
  key = (idx, in_escaped_json)
  if opaque_tok_end_cache is not None and key in opaque_tok_end_cache:
    return opaque_tok_end_cache[key]
  n = len(text)
  res: int | None = None
  if not (
      idx >= n
      or text[idx].isspace()
      or text[idx] in (";", ",", "{", "[", "(", ")", "]", "}", "=", ":")
      or (in_escaped_json and text[idx] == '"')
      or _is_cookie_header_end(text, idx, in_escaped_json=in_escaped_json)
      or _is_nested_cookie_hdr_at(text, idx)
  ):
    k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
    if (
        k > idx
        and any(c.isalnum() for c in text[idx:k])
        and not (k < n and text[k] in ("=", ":"))
        and _COOKIE_KV_CONN_RE.match(text, k) is None
        and _is_opaque_or_unclosed_quoted_cookie_tok(
            text[idx:k], opaque_tok_cache=opaque_tok_cache
        )
    ):
      res = k
  if opaque_tok_end_cache is not None:
    opaque_tok_end_cache[key] = res
  return res


def _is_glued_quote_secret_start(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
) -> bool:
  """Returns True when ``pos`` begins a glued secret/non-delimiter quote."""
  n = len(text)
  if pos >= n:
    return False
  stop_chars = (",", "}", "]", ")", ";", ":", '"', "'", "\r", "\n")
  if text[pos] in ('"', "'") and not (in_escaped_json and text[pos] == '"'):
    body_start = pos + 1
  elif (lbs := _odd_escaped_dq_lead_bs(text, pos)) > 0:
    body_start = pos + lbs + 1
  else:
    return False
  if body_start >= n:
    return False
  ch = text[body_start]
  if ch in stop_chars or _is_cookie_header_end(
      text, body_start, in_escaped_json=in_escaped_json
  ):
    return False
  if (
      in_escaped_json
      and ch == "\\"
      and body_start + 1 < n
      and text[body_start + 1] in ("n", "r", "t")
  ):
    return False
  if not ch.isspace():
    return True
  trimmed = _skip_cookie_hws(text, body_start, in_escaped_json=in_escaped_json)
  if (
      trimmed >= n
      or text[trimmed] in stop_chars
      or _odd_escaped_dq_lead_bs(text, trimmed) > 0
      or _is_cookie_header_end(text, trimmed, in_escaped_json=in_escaped_json)
  ):
    return False
  return (
      _scan_cookie_quoted_token_end(
          text,
          pos,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
      )
      is not None
  )


def _has_no_sep_after_quoted_at(
    text: str,
    idx: int,
    *,
    glued_after_q: bool = False,
    from_comma_q: bool = False,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    allow_eol_after_cont: bool = False,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> bool:
  """Returns True when a quoted token may step with no separator to ``idx``."""
  if idx >= len(text) or _is_nested_cookie_hdr_at(text, idx):
    return False
  if text[idx] in ("{", "[", "("):
    return _cookie_chain_continues(
        text,
        idx,
        "C",
        is_set_cookie=is_set_cookie,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        allow_eol_after_cont=True,
        chain_cache=chain_cache,
        cont_end_fn=cont_end_fn,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        non_prose_cache=non_prose_cache,
        scrubbed_cont_cache=scrubbed_cont_cache,
        diag_cont_cache=diag_cont_cache,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
        mid_seg_cache=mid_seg_cache,
        opaque_tok_cache=opaque_tok_cache,
        opaque_tok_end_cache=opaque_tok_end_cache,
    )
  if _starts_cookie_ws_eq_pair(
      text, idx, in_escaped_json=in_escaped_json
  ) or _starts_nonempty_nameless_cookie_eq(
      text, idx, in_escaped_json=in_escaped_json
  ):
    return True
  q_end = _scan_cookie_quoted_token_end(
      text,
      idx,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
  )
  if q_end is not None:
    if glued_after_q:
      return _is_glued_quote_secret_start(
          text,
          idx,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
      )
    if _is_valid_after_cookie_quote(
        text, q_end, in_escaped_json=in_escaped_json
    ):
      if _is_single_token_quoted(text, idx, q_end):
        return True
      after_q2, semi2, comma2 = _advance_cookie_sep(
          text,
          q_end,
          in_escaped_json=in_escaped_json,
          allow_comma=True,
          allow_bs=True,
      )
      if (
          semi2
          or comma2
          or not _is_cookie_header_end(
              text, after_q2, in_escaped_json=in_escaped_json
          )
      ):
        return True
  if (
      _scan_no_sep_opaque_cookie_tok_end(
          text,
          idx,
          in_escaped_json=in_escaped_json,
          opaque_tok_cache=opaque_tok_cache,
          opaque_tok_end_cache=opaque_tok_end_cache,
      )
      is not None
  ):
    return True
  if (
      glued_after_q
      and not from_comma_q
      and not _is_nested_cookie_hdr_at(text, idx)
      and text[idx] not in (";", ",", "{", "[", "(", ")", "]", "}", "=", ":")
      and not (in_escaped_json and text[idx] == '"')
      and not _is_cookie_header_end(text, idx, in_escaped_json=in_escaped_json)
  ):
    if _is_glued_quote_secret_start(
        text,
        idx,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
    ):
      return True
    bare_k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
    if (
        bare_k > idx
        and any(c.isalnum() for c in text[idx:bare_k])
        and not (bare_k < len(text) and text[bare_k] in ("=", ":"))
        and _COOKIE_KV_CONN_RE.match(text, bare_k) is None
    ):
      return True
  return False


def _cookie_chain_continues(
    text: str,
    pos: int,
    node_kind: str,
    *,
    node_end: int | None = None,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    from_semi: bool = False,
    allow_eol_after_cont: bool = False,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> bool:
  """Iteratively checks whether a cookie chain node reaches a valid tail."""
  n = len(text)
  if pos < n and _is_nested_cookie_hdr_at(text, pos):
    return False
  local_edq_memo = edq_memo if edq_memo is not None else {}
  local_mid_seg_cache: CookieMidSegCache = (
      mid_seg_cache if mid_seg_cache is not None else {}
  )
  has_cont_fn = cont_end_fn is not None
  resolved_kind = node_kind
  if node_kind == "M":
    if (
        not from_semi
        and pos < n
        and (text[pos] in ('"', "'") or _odd_escaped_dq_lead_bs(text, pos) > 0)
    ):
      return False
    mid_res = _scan_cookie_mid_segment(
        text,
        pos,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        from_semi=from_semi,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        mid_seg_cache=local_mid_seg_cache,
        edq_memo=local_edq_memo,
        line_last_edq=line_last_edq,
        opaque_tok_cache=opaque_tok_cache,
    )
    if mid_res is None:
      return False
    m_kind, node_end = mid_res
    if node_end == pos + 1 and pos < n and text[pos] in ('"', "'"):
      return False
    resolved_kind = "D" if m_kind == "DIAG" else "B"
  elif node_end is None:
    if node_kind == "C":
      if cont_end_fn is not None:
        node_end = cont_end_fn(pos)
      else:
        node_end, _, _ = _find_cookie_diag_container_end(
            text,
            pos,
            max_len=65536,
            esc_quote_mode=in_escaped_json,
            line_last_edq=line_last_edq,
            edq_memo=local_edq_memo,
        )
    elif node_kind == "Q":
      node_end = _scan_cookie_quoted_token_end(
          text,
          pos,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
      )
    elif node_kind == "F":
      k = _scan_cookie_bare_token(text, pos, in_escaped_json=in_escaped_json)
      node_end = k if k > pos else None
    elif node_kind == "B":
      if pos < n and text[pos] == "=":
        mid_res = _scan_cookie_mid_segment(
            text,
            pos,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            mid_seg_cache=local_mid_seg_cache,
            edq_memo=local_edq_memo,
            line_last_edq=line_last_edq,
            opaque_tok_cache=opaque_tok_cache,
        )
        node_end = mid_res[1] if mid_res is not None else None
      else:
        k = _scan_cookie_bare_token(text, pos, in_escaped_json=in_escaped_json)
        node_end = k if k > pos else None
    elif node_kind == "D":
      k = _scan_cookie_bare_token(text, pos, in_escaped_json=in_escaped_json)
      if (
          k > pos
          and not (
              k < n
              and (
                  text[k] in ("=", ":")
                  or _COOKIE_KV_CONN_RE.match(text, k) is not None
              )
          )
          and text[pos:k].lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
      ):
        node_end = k
      else:
        node_end = None
    if node_end is None:
      return False
  cur_start = pos
  cur_end = node_end
  cur_kind = resolved_kind
  prev_comma = False
  if cur_kind == "Q" and not from_semi and cur_start > 0:
    prev_c = cur_start - 1
    while prev_c >= 0 and text[prev_c] in (" ", "\t"):
      prev_c -= 1
    prev_comma = prev_c >= 0 and text[prev_c] == ","
  if prev_comma and not _is_valid_after_cookie_quote(
      text, cur_end, in_escaped_json=in_escaped_json
  ):
    return False
  cur_q_semi = (
      cur_kind == "Q"
      and from_semi
      and _is_single_token_quoted(text, cur_start, cur_end)
  )
  cur_require_pair = (
      cur_kind == "D"
      or (
          cur_kind == "Q"
          and not _is_single_token_quoted(text, cur_start, cur_end)
      )
      or (
          cur_kind == "C"
          and (
              not _is_secret_bearing_cookie_paren(
                  text,
                  cur_start,
                  cur_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  line_last_edq=line_last_edq,
                  edq_memo=local_edq_memo,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  opaque_tok_cache=opaque_tok_cache,
              )
              if text[cur_start] == "("
              else not _is_cookie_non_prose_container(
                  text,
                  cur_start,
                  cur_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
              )
          )
      )
      or (
          cur_kind == "B"
          and not (
              from_semi
              and allow_eol_after_cont
              and (
                  _starts_nonempty_nameless_cookie_eq(
                      text, cur_start, in_escaped_json=in_escaped_json
                  )
                  if text[cur_start : cur_start + 1] == "="
                  else (
                      _is_opaque_nameless_cookie_token(
                          text[cur_start:cur_end].strip(),
                          opaque_tok_cache=opaque_tok_cache,
                      )
                      or _is_semi_eol_unclosed_quoted_cookie_seg(
                          text[cur_start:cur_end].strip(),
                          in_escaped_json=in_escaped_json,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          opaque_tok_cache=opaque_tok_cache,
                      )
                  )
              )
          )
      )
  )
  visited: list[CookieChainCacheKey] = []

  def _finish(res: bool) -> bool:
    if chain_cache is not None:
      for key in visited:
        chain_cache[key] = res
    return res

  while True:
    state_key: CookieChainCacheKey = (
        cur_start,
        cur_kind,
        cur_q_semi,
        allow_eol_after_cont,
        cur_require_pair,
        is_set_cookie,
        in_escaped_json,
        has_unclosed_sq,
        has_unclosed_dq,
        has_cont_fn,
        _depth,
        _cookie_depth,
    )
    if chain_cache is not None:
      if state_key in chain_cache:
        return _finish(chain_cache[state_key])
      if (
          (
              not cur_require_pair
              and chain_cache.get(
                  (
                      cur_start,
                      cur_kind,
                      cur_q_semi,
                      allow_eol_after_cont,
                      True,
                      is_set_cookie,
                      in_escaped_json,
                      has_unclosed_sq,
                      has_unclosed_dq,
                      has_cont_fn,
                      _depth,
                      _cookie_depth,
                  )
              )
              is True
          )
          or (
              allow_eol_after_cont
              and chain_cache.get(
                  (
                      cur_start,
                      cur_kind,
                      cur_q_semi,
                      False,
                      cur_require_pair,
                      is_set_cookie,
                      in_escaped_json,
                      has_unclosed_sq,
                      has_unclosed_dq,
                      has_cont_fn,
                      _depth,
                      _cookie_depth,
                  )
              )
              is True
          )
          or (
              allow_eol_after_cont
              and not cur_require_pair
              and chain_cache.get(
                  (
                      cur_start,
                      cur_kind,
                      cur_q_semi,
                      False,
                      True,
                      is_set_cookie,
                      in_escaped_json,
                      has_unclosed_sq,
                      has_unclosed_dq,
                      has_cont_fn,
                      _depth,
                      _cookie_depth,
                  )
              )
              is True
          )
      ):
        visited.append(state_key)
        return _finish(True)
    visited.append(state_key)
    after_sep, saw_semi, saw_comma = _advance_cookie_sep(
        text,
        cur_end,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    if (
        cur_kind in ("F", "B")
        and saw_semi
        and not cur_require_pair
        and allow_eol_after_cont
    ):
      return _finish(True)
    if _is_cookie_header_end(text, after_sep, in_escaped_json=in_escaped_json):
      if cur_require_pair:
        return _finish(False)
      return _finish(
          (cur_kind == "B" and allow_eol_after_cont)
          or (
              cur_kind == "Q"
              and _is_single_token_quoted(text, cur_start, cur_end)
          )
          or (cur_kind == "C" and allow_eol_after_cont and not cur_require_pair)
      )
    if after_sep < n and _is_nested_cookie_hdr_at(text, after_sep):
      return _finish(False)
    cand = _skip_cookie_benign_bs_runs(
        text, after_sep, in_escaped_json=in_escaped_json
    )
    if cand > after_sep and cand < n and _is_nested_cookie_hdr_at(text, cand):
      return _finish(False)
    if not (saw_semi or saw_comma):
      no_sep_positions = (after_sep, cand) if cand > after_sep else (after_sep,)
      adj_cont_pos = (
          after_sep
          if after_sep < n and text[after_sep] in ("{", "[", "(")
          else (cand if cand < n and text[cand] in ("{", "[", "(") else -1)
      )
      if cur_kind in ("C", "D", "Q") and adj_cont_pos >= 0:
        nxt_end = (
            cont_end_fn(adj_cont_pos)
            if cont_end_fn is not None
            else _find_cookie_diag_container_end(
                text,
                adj_cont_pos,
                max_len=65536,
                esc_quote_mode=in_escaped_json,
                line_last_edq=line_last_edq,
                edq_memo=local_edq_memo,
            )[0]
        )
        if nxt_end is not None:
          is_non_prose_adj = (
              _is_secret_bearing_cookie_paren(
                  text,
                  adj_cont_pos,
                  nxt_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  line_last_edq=line_last_edq,
                  edq_memo=local_edq_memo,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  opaque_tok_cache=opaque_tok_cache,
              )
              if text[adj_cont_pos] == "("
              else _is_cookie_non_prose_container(
                  text,
                  adj_cont_pos,
                  nxt_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
              )
          )
          if not is_non_prose_adj:
            cur_require_pair = True
          else:
            cur_require_pair = False
            allow_eol_after_cont = True
          cur_start = adj_cont_pos
          cur_end = nxt_end
          cur_kind = "C"
          cur_q_semi = False
          continue
      if cur_kind in ("C", "D", "Q"):
        no_sep_advanced = False
        for idx in no_sep_positions:
          if _starts_cookie_ws_eq_pair(
              text, idx, in_escaped_json=in_escaped_json
          ):
            diag_p_end = _scan_cookie_diag_kv_phrase_end(
                text,
                idx,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            if diag_p_end is None:
              return _finish(True)
            cur_start = idx
            cur_end = diag_p_end
            cur_kind = "D"
            cur_require_pair = not allow_eol_after_cont
            cur_q_semi = False
            no_sep_advanced = True
            break
          if _starts_nonempty_nameless_cookie_eq(
              text, idx, in_escaped_json=in_escaped_json
          ):
            return _finish(True)
          q_end = _scan_cookie_quoted_token_end(
              text,
              idx,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
          )
          if q_end is not None and (
              (
                  idx == cur_end
                  and _is_glued_quote_secret_start(
                      text,
                      idx,
                      in_escaped_json=in_escaped_json,
                      has_unclosed_sq=has_unclosed_sq,
                      has_unclosed_dq=has_unclosed_dq,
                  )
              )
              or _is_valid_after_cookie_quote(
                  text, q_end, in_escaped_json=in_escaped_json
              )
          ):
            next_single = _is_single_token_quoted(text, idx, q_end)
            if (
                cur_kind == "Q"
                and idx == cur_end
                and not next_single
                and _glued_quote_mid_continues(
                    text,
                    idx,
                    is_set_cookie=is_set_cookie,
                    in_escaped_json=in_escaped_json,
                    has_unclosed_sq=has_unclosed_sq,
                    has_unclosed_dq=has_unclosed_dq,
                    chain_cache=chain_cache,
                    cont_end_fn=cont_end_fn,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    non_prose_cache=non_prose_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                    diag_cont_cache=diag_cont_cache,
                    line_last_edq=line_last_edq,
                    edq_memo=local_edq_memo,
                    mid_seg_cache=local_mid_seg_cache,
                    opaque_tok_cache=opaque_tok_cache,
                    opaque_tok_end_cache=opaque_tok_end_cache,
                )
            ):
              return _finish(True)
            is_diag_q = _is_quoted_cookie_diag_token(
                text,
                idx,
                q_end,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            can_eol_q = next_single and (
                allow_eol_after_cont
                or (cur_kind == "C" and not cur_require_pair)
                or not is_diag_q
            )
            if can_eol_q:
              allow_eol_after_cont = True
            cur_start = idx
            cur_end = q_end
            cur_kind = "Q"
            cur_q_semi = False
            cur_require_pair = not can_eol_q
            no_sep_advanced = True
            break
          opaque_end = _scan_no_sep_opaque_cookie_tok_end(
              text,
              idx,
              in_escaped_json=in_escaped_json,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          if opaque_end is not None:
            can_eol_b = (
                allow_eol_after_cont
                or cur_kind in ("C", "D", "Q")
                or cur_start == pos
            )
            if can_eol_b:
              allow_eol_after_cont = True
            cur_start = idx
            cur_end = opaque_end
            cur_kind = "B"
            cur_q_semi = False
            cur_require_pair = not can_eol_b
            no_sep_advanced = True
            break
          if (
              cur_kind == "Q"
              and idx == cur_end
              and _glued_quote_mid_continues(
                  text,
                  idx,
                  is_set_cookie=is_set_cookie,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  chain_cache=chain_cache,
                  cont_end_fn=cont_end_fn,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  line_last_edq=line_last_edq,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=local_mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
          ):
            return _finish(True)
          if (
              cur_kind == "Q"
              and idx == cur_end
              and not _is_nested_cookie_hdr_at(text, idx)
              and text[idx]
              not in (";", ",", "{", "[", "(", ")", "]", "}", "=", ":")
              and not (in_escaped_json and text[idx] == '"')
              and not _is_cookie_header_end(
                  text, idx, in_escaped_json=in_escaped_json
              )
          ):
            bare_k = _scan_cookie_bare_token(
                text, idx, in_escaped_json=in_escaped_json
            )
            if (
                bare_k > idx
                and any(c.isalnum() for c in text[idx:bare_k])
                and not (bare_k < n and text[bare_k] in ("=", ":"))
                and _COOKIE_KV_CONN_RE.match(text, bare_k) is None
            ):
              cur_start = idx
              cur_end = bare_k
              cur_kind = "B"
              cur_q_semi = False
              cur_require_pair = not allow_eol_after_cont
              no_sep_advanced = True
              break
        if no_sep_advanced:
          continue
      return _finish(False)
    probe_positions = (after_sep, cand) if cand > after_sep else (after_sep,)
    allow_diag = (not cur_require_pair) and (
        (cur_kind == "Q" and _is_single_token_quoted(text, cur_start, cur_end))
        or (cur_kind == "F" and allow_eol_after_cont)
        or allow_eol_after_cont
    )
    for idx in probe_positions:
      if _starts_cookie_ws_eq_pair(
          text, idx, in_escaped_json=in_escaped_json
      ) and (
          not cur_require_pair
          or _scan_cookie_diag_kv_phrase_end(
              text,
              idx,
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          is None
      ):
        return _finish(True)
      if _starts_nonempty_nameless_cookie_eq(
          text, idx, in_escaped_json=in_escaped_json
      ):
        return _finish(True)
      if is_set_cookie and not cur_require_pair and allow_eol_after_cont:
        k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
        if (
            k > idx
            and not (
                k < n
                and (
                    text[k] in ("=", ":")
                    or _COOKIE_KV_CONN_RE.match(text, k) is not None
                )
            )
            and text[idx:k].lower() in _SET_COOKIE_BOOL_ATTRS
        ):
          return _finish(True)
      if allow_diag and (
          _starts_cookie_diag_non_eq_at(
              text, idx, in_escaped_json=in_escaped_json
          )
          or (
              idx < n
              and text[idx] in ("{", "[", "(")
              and _scan_cookie_diag_container_end(
                  text,
                  idx,
                  in_escaped_json=in_escaped_json,
                  cont_end_fn=cont_end_fn,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  line_last_edq=line_last_edq,
                  edq_memo=local_edq_memo,
              )
              is not None
          )
      ):
        return _finish(True)
    if (
        cur_kind == "Q"
        and saw_semi
        and cur_q_semi
        and not cur_require_pair
        and _is_single_token_quoted(text, cur_start, cur_end)
        and not any(
            (
                k := _scan_cookie_bare_token(
                    text, idx, in_escaped_json=in_escaped_json
                )
            )
            > idx
            and k < n
            and text[k] == ":"
            for idx in probe_positions
        )
    ):
      return _finish(True)
    advanced = False
    if saw_semi or saw_comma:
      for idx in probe_positions:
        k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
        if _starts_cookie_diag_non_eq_at(
            text, idx, in_escaped_json=in_escaped_json
        ):
          d_end = _scan_cookie_diag_non_eq_end(text, text[idx:k], k)
          if d_end is not None:
            cur_start = idx
            cur_end = d_end
            cur_kind = "D"
            cur_q_semi = False
            cur_require_pair = True
            advanced = True
            break
        diag_c = (
            _scan_cookie_diag_container_end(
                text,
                idx,
                in_escaped_json=in_escaped_json,
                cont_end_fn=cont_end_fn,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                diag_cont_cache=diag_cont_cache,
                line_last_edq=line_last_edq,
                edq_memo=local_edq_memo,
            )
            if idx < n and text[idx] in ("{", "[", "(")
            else None
        )
        d_end = (
            diag_c[0]
            if diag_c is not None
            else _scan_cookie_diag_kv_phrase_end(
                text,
                idx,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
        )
        if d_end is not None:
          cur_start = idx
          cur_end = d_end
          cur_kind = "D"
          cur_q_semi = False
          cur_require_pair = True
          advanced = True
          break
        if (
            k > idx
            and not (
                k < n
                and (
                    text[k] in ("=", ":")
                    or _COOKIE_KV_CONN_RE.match(text, k) is not None
                )
            )
            and text[idx:k].lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
        ):
          cur_start = idx
          cur_end = k
          cur_kind = "D"
          cur_q_semi = False
          cur_require_pair = True
          advanced = True
          break
    if advanced:
      continue
    check_pos = (after_sep,) if cur_kind == "C" else probe_positions
    for idx in check_pos:
      if idx < n and text[idx] in ("{", "[", "("):
        if cont_end_fn is not None:
          nxt_end = cont_end_fn(idx)
        else:
          nxt_end, _, _ = _find_cookie_diag_container_end(
              text,
              idx,
              max_len=65536,
              esc_quote_mode=in_escaped_json,
              line_last_edq=line_last_edq,
              edq_memo=local_edq_memo,
          )
        if nxt_end is not None:
          is_non_prose_c = (
              _is_secret_bearing_cookie_paren(
                  text,
                  idx,
                  nxt_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  line_last_edq=line_last_edq,
                  edq_memo=local_edq_memo,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  opaque_tok_cache=opaque_tok_cache,
              )
              if text[idx] == "("
              else _is_cookie_non_prose_container(
                  text,
                  idx,
                  nxt_end,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
              )
          )
          if not is_non_prose_c:
            cur_require_pair = True
          else:
            cur_require_pair = False
            allow_eol_after_cont = True
          cur_start = idx
          cur_end = nxt_end
          cur_kind = "C"
          cur_q_semi = False
          advanced = True
          break
    if advanced:
      continue
    if is_set_cookie:
      for idx in probe_positions:
        k = _scan_cookie_bare_token(text, idx, in_escaped_json=in_escaped_json)
        if k > idx and not (
            k < n
            and (
                text[k] in ("=", ":")
                or _COOKIE_KV_CONN_RE.match(text, k) is not None
            )
        ):
          tok = text[idx:k]
          if (
              _SET_COOKIE_EXT_FLAG_RE.fullmatch(tok) is not None
              and _CRITICAL_ERROR_MARKERS_RE.fullmatch(tok) is None
              and tok.lower() not in _SAFE_AUTH_STATUS_VALUES
          ):
            cur_start = idx
            cur_end = k
            cur_kind = "F"
            cur_q_semi = False
            advanced = True
            break
    if advanced:
      continue
    for idx in probe_positions:
      q_end = _scan_cookie_quoted_token_end(
          text,
          idx,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
      )
      if q_end is not None and (
          saw_semi
          or _is_valid_after_cookie_quote(
              text, q_end, in_escaped_json=in_escaped_json
          )
      ):
        after_q = _skip_cookie_hws(text, q_end, in_escaped_json=in_escaped_json)
        after_q_bs = _skip_cookie_benign_bs_runs(
            text, after_q, in_escaped_json=in_escaped_json
        )
        if (
            after_q >= n
            or text[after_q]
            in (";", ",", "{", "[", "(", ")", "]", "}", "\r", "\n")
            or (in_escaped_json and text[after_q] == '"')
            or _is_cookie_header_end(
                text, after_q, in_escaped_json=in_escaped_json
            )
            or _has_no_sep_after_quoted_at(
                text,
                after_q,
                glued_after_q=(after_q == q_end),
                from_comma_q=(
                    not saw_semi and idx > 0 and text[idx - 1] == ","
                ),
                is_set_cookie=is_set_cookie,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                allow_eol_after_cont=allow_eol_after_cont,
                chain_cache=chain_cache,
                cont_end_fn=cont_end_fn,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                non_prose_cache=non_prose_cache,
                scrubbed_cont_cache=scrubbed_cont_cache,
                diag_cont_cache=diag_cont_cache,
                line_last_edq=line_last_edq,
                edq_memo=local_edq_memo,
                mid_seg_cache=local_mid_seg_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
            )
            or (
                after_q_bs > after_q
                and (
                    after_q_bs >= n
                    or text[after_q_bs]
                    in (";", ",", "{", "[", "(", ")", "]", "}", "\r", "\n")
                    or _is_cookie_header_end(
                        text, after_q_bs, in_escaped_json=in_escaped_json
                    )
                    or _has_no_sep_after_quoted_at(
                        text,
                        after_q_bs,
                        is_set_cookie=is_set_cookie,
                        in_escaped_json=in_escaped_json,
                        has_unclosed_sq=has_unclosed_sq,
                        has_unclosed_dq=has_unclosed_dq,
                        allow_eol_after_cont=allow_eol_after_cont,
                        chain_cache=chain_cache,
                        cont_end_fn=cont_end_fn,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                        non_prose_cache=non_prose_cache,
                        scrubbed_cont_cache=scrubbed_cont_cache,
                        diag_cont_cache=diag_cont_cache,
                        line_last_edq=line_last_edq,
                        edq_memo=local_edq_memo,
                        mid_seg_cache=local_mid_seg_cache,
                        opaque_tok_cache=opaque_tok_cache,
                        opaque_tok_end_cache=opaque_tok_end_cache,
                    )
                )
            )
        ):
          next_single = _is_single_token_quoted(text, idx, q_end)
          cur_q_semi = (
              next_single
              if saw_semi
              else (cur_kind == "Q" and cur_q_semi and next_single)
          )
          cur_require_pair = cur_require_pair or (not next_single)
          cur_start = idx
          cur_end = q_end
          cur_kind = "Q"
          advanced = True
          break
    if advanced:
      continue
    for idx in probe_positions:
      is_q_lead = idx < n and (
          text[idx] in ('"', "'") or _odd_escaped_dq_lead_bs(text, idx) > 0
      )
      if is_q_lead and not saw_semi:
        continue
      mid_res = _scan_cookie_mid_segment(
          text,
          idx,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
          from_semi=saw_semi,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          mid_seg_cache=local_mid_seg_cache,
          edq_memo=local_edq_memo,
          line_last_edq=line_last_edq,
          opaque_tok_cache=opaque_tok_cache,
      )
      if (
          mid_res is not None
          and mid_res[1] == idx + 1
          and idx < n
          and text[idx] in ('"', "'")
      ):
        mid_res = None
      if mid_res is not None:
        m_kind, m_end = mid_res
        cur_start = idx
        cur_end = m_end
        cur_q_semi = False
        if m_kind == "DIAG":
          cur_kind = "D"
          cur_require_pair = True
        else:
          tok = text[idx:m_end]
          can_end_opaque = (
              saw_semi
              and allow_eol_after_cont
              and (
                  _starts_nonempty_nameless_cookie_eq(
                      text, idx, in_escaped_json=in_escaped_json
                  )
                  if text[idx : idx + 1] == "="
                  else (
                      _is_opaque_nameless_cookie_token(
                          tok.strip(), opaque_tok_cache=opaque_tok_cache
                      )
                      or _is_semi_eol_unclosed_quoted_cookie_seg(
                          tok.strip(),
                          in_escaped_json=in_escaped_json,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          opaque_tok_cache=opaque_tok_cache,
                      )
                  )
              )
          )
          cur_kind = "B"
          cur_require_pair = not can_end_opaque
        advanced = True
        break
    if advanced:
      continue
    return _finish(False)


def _scan_cookie_leading_container(
    text: str,
    pos: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    allow_eol: bool = False,
    cache: dict[tuple[int, bool], int | None] | None = None,
    ext_flag_cache: dict[tuple[int, int, bool], bool] | None = None,
    cont_cache: (
        dict[tuple[int, bool], tuple[int, str | None] | None] | None
    ) = None,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> tuple[int, str | None] | None:
  """Returns leading container span when followed by a ``name=val`` pair."""
  del cache, ext_flag_cache
  if pos >= len(text) or text[pos] not in ("{", "[", "("):
    return None
  cont_key = (pos, allow_eol)
  if cont_cache is not None and cont_key in cont_cache:
    return cont_cache[cont_key]
  local_edq_memo = edq_memo if edq_memo is not None else {}
  if cont_end_fn is not None:
    first_end = cont_end_fn(pos)
  else:
    first_end, _, _ = _find_cookie_diag_container_end(
        text,
        pos,
        max_len=65536,
        esc_quote_mode=in_escaped_json,
        line_last_edq=line_last_edq,
        edq_memo=local_edq_memo,
    )
  if first_end is None:
    if cont_cache is not None:
      cont_cache[cont_key] = None
    return None
  local_diag_cache = diag_cont_cache if diag_cont_cache is not None else {}
  if not _cookie_chain_continues(
      text,
      pos,
      "C",
      node_end=first_end,
      is_set_cookie=is_set_cookie,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      allow_eol_after_cont=allow_eol,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=local_diag_cache,
      line_last_edq=line_last_edq,
      edq_memo=local_edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  ):
    if cont_cache is not None:
      cont_cache[cont_key] = None
    return None
  res = _scan_cookie_diag_container_end(
      text,
      pos,
      in_escaped_json=in_escaped_json,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      diag_cont_cache=local_diag_cache,
      line_last_edq=line_last_edq,
      edq_memo=local_edq_memo,
  )
  if res is None:
    res = (first_end, "[REDACTED]")
  if cont_cache is not None:
    cont_cache[cont_key] = res
  return res


def _is_set_cookie_ext_flag(
    text: str,
    pair_name: str,
    end_pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    allow_eol: bool = False,
    cache: dict[tuple[int, bool], int | None] | None = None,
    ext_flag_cache: dict[tuple[int, int, bool], bool] | None = None,
    cont_cache: (
        dict[tuple[int, bool], tuple[int, str | None] | None] | None
    ) = None,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> bool:
  """Returns True when ``pair_name`` is a Set-Cookie boolean/extension flag."""
  del cache, cont_cache
  low = pair_name.lower()
  if low in _SET_COOKIE_BOOL_ATTRS:
    if allow_eol:
      return True
  elif (
      _SET_COOKIE_EXT_FLAG_RE.fullmatch(pair_name) is None
      or _CRITICAL_ERROR_MARKERS_RE.fullmatch(pair_name) is not None
      or low in _SAFE_AUTH_STATUS_VALUES
  ):
    return False
  flag_key = (end_pos, len(pair_name), allow_eol)
  if ext_flag_cache is not None and flag_key in ext_flag_cache:
    return ext_flag_cache[flag_key]
  local_diag_cache = diag_cont_cache if diag_cont_cache is not None else {}
  res = _cookie_chain_continues(
      text,
      end_pos - len(pair_name),
      "F",
      node_end=end_pos,
      is_set_cookie=True,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      allow_eol_after_cont=allow_eol,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=local_diag_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  )
  if ext_flag_cache is not None:
    ext_flag_cache[flag_key] = res
  return res


def _starts_set_cookie_ext_flag_at(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    allow_eol: bool = False,
    cache: dict[tuple[int, bool], int | None] | None = None,
    ext_flag_cache: dict[tuple[int, int, bool], bool] | None = None,
    cont_cache: (
        dict[tuple[int, bool], tuple[int, str | None] | None] | None
    ) = None,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> bool:
  """Returns True when ``pos`` begins a Set-Cookie boolean/extension flag."""
  n = len(text)
  k = _scan_cookie_bare_token(text, pos, in_escaped_json=in_escaped_json)
  if k <= pos or (
      k < n
      and (
          text[k] == "="
          or text[k] == ":"
          or _COOKIE_KV_CONN_RE.match(text, k) is not None
      )
  ):
    return False
  return _is_set_cookie_ext_flag(
      text,
      text[pos:k],
      k,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      allow_eol=allow_eol,
      cache=cache,
      ext_flag_cache=ext_flag_cache,
      cont_cache=cont_cache,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=diag_cont_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  )


def _scan_cookie_quoted_token_end(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    ignore_kv_colon: bool = False,
) -> int | None:
  """Scans a single-line quoted cookie token and returns its end offset."""
  if pos >= len(text):
    return None
  lead_bs = _odd_escaped_dq_lead_bs(text, pos)
  if lead_bs > 0 and not (in_escaped_json and lead_bs == 1 and has_unclosed_dq):
    edq_start = pos + lead_bs - 1
    if ignore_kv_colon or not _quote_opens_kv_at(
        text,
        edq_start,
        escaped_dq=True,
        allow_semicolon_key=True,
        allow_eq_connector=False,
    ):
      end_q, _, _ = _scan_same_line_escaped_dq_end(
          text, edq_start, lead_bs=lead_bs
      )
      return end_q
    return None
  if (text[pos] == "'" and not has_unclosed_sq) or (
      text[pos] == '"' and not in_escaped_json and not has_unclosed_dq
  ):
    if ignore_kv_colon or not _quote_opens_kv_at(
        text,
        pos,
        escaped_dq=False,
        allow_semicolon_key=True,
        allow_eq_connector=False,
    ):
      return _scan_same_line_quote_end(
          text, pos, in_escaped_json=in_escaped_json
      )
  return None


_COOKIE_COLON_DIAG_EXTRA_KEYS = frozenset(
    {"detail", "details", "note", "message", "msg"}
)


def _scan_cookie_quoted_colon_kv_end(
    text: str,
    pos: int,
    *,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
) -> tuple[int, bool] | None:
  """Scans a quoted ``key: val`` segment up to ``;`` or ``,``."""
  n = len(text)
  if pos >= n or _opens_nested_quoted_cookie_hdr_at(
      text, pos, in_escaped_json=in_escaped_json
  ):
    return None
  key_end = _scan_cookie_quoted_token_end(
      text,
      pos,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      ignore_kv_colon=True,
  )
  if key_end is None:
    return None
  colon_p = _skip_cookie_hws(text, key_end, in_escaped_json=in_escaped_json)
  if colon_p >= n or text[colon_p] != ":":
    return None
  val_p = _skip_cookie_hws(text, colon_p + 1, in_escaped_json=in_escaped_json)
  if (
      val_p >= n
      or text[val_p] in (";", ",", ")", "]", "}", "\r", "\n")
      or (in_escaped_json and text[val_p] == '"')
      or _is_cookie_header_end(text, val_p, in_escaped_json=in_escaped_json)
  ):
    return None
  val_q_end: int | None = None
  kv_end: int | None = None
  if text[val_p] in ('"', "'") or _odd_escaped_dq_lead_bs(text, val_p) > 0:
    val_q_end = _scan_cookie_quoted_token_end(
        text,
        val_p,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        ignore_kv_colon=True,
    )
    if val_q_end is not None:
      after_vq = _skip_cookie_hws(
          text, val_q_end, in_escaped_json=in_escaped_json
      )
      after_vq_bs = _skip_cookie_benign_bs_runs(
          text, after_vq, in_escaped_json=in_escaped_json
      )
      if (
          after_vq >= n
          or text[after_vq] in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and text[after_vq] == '"')
          or _is_cookie_header_end(
              text, after_vq, in_escaped_json=in_escaped_json
          )
          or (
              after_vq_bs > after_vq
              and (
                  after_vq_bs >= n
                  or text[after_vq_bs] in (";", ",", ")", "]", "}", "\r", "\n")
                  or _is_cookie_header_end(
                      text, after_vq_bs, in_escaped_json=in_escaped_json
                  )
              )
          )
      ):
        kv_end = val_q_end
  elif text[val_p] in ("{", "[", "("):
    c_end, _, _ = _find_cookie_diag_container_end(
        text,
        val_p,
        max_len=1024,
        esc_quote_mode=in_escaped_json,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
    )
    if c_end is not None:
      after_c = _skip_cookie_hws(text, c_end, in_escaped_json=in_escaped_json)
      if (
          after_c >= n
          or text[after_c] in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and text[after_c] == '"')
          or _is_cookie_header_end(
              text, after_c, in_escaped_json=in_escaped_json
          )
      ):
        kv_end = c_end
  if kv_end is None:
    cur = val_p
    trimmed = val_p
    while cur < n:
      ch = text[cur]
      if (
          ch in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and ch == '"')
          or (
              in_escaped_json
              and _is_cookie_header_end(text, cur, in_escaped_json=True)
          )
      ):
        break
      if ch == "\\":
        bs_after = _skip_cookie_benign_bs_runs(
            text, cur, in_escaped_json=in_escaped_json
        )
        if bs_after > cur and (
            bs_after >= n
            or text[bs_after] in (";", ",", ")", "]", "}", "\r", "\n")
            or _is_cookie_header_end(
                text, bs_after, in_escaped_json=in_escaped_json
            )
        ):
          break
        if _odd_escaped_dq_lead_bs(text, cur) > 0:
          q_e = _scan_cookie_quoted_token_end(
              text,
              cur,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              ignore_kv_colon=True,
          )
          if q_e is not None:
            trimmed = q_e
            cur = q_e
            continue
      if ch in ('"', "'"):
        q_e = _scan_cookie_quoted_token_end(
            text,
            cur,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            ignore_kv_colon=True,
        )
        if q_e is not None:
          trimmed = q_e
          cur = q_e
          continue
      elif ch in ("{", "[", "("):
        c_e, _, _ = _find_cookie_diag_container_end(
            text,
            cur,
            max_len=1024,
            esc_quote_mode=in_escaped_json,
            line_last_edq=line_last_edq,
            edq_memo=edq_memo,
        )
        if c_e is not None:
          trimmed = c_e
          cur = c_e
          continue
      if not ch.isspace():
        trimmed = cur + 1
      cur += 1
    kv_end = trimmed if trimmed > val_p else None
  if kv_end is None or kv_end <= val_p:
    return None
  key_inner = _extract_quoted_cookie_inner(text, pos, key_end)
  if key_inner is None:
    return (kv_end, False)
  norm_k = _normalize_key_name(key_inner)
  if is_sensitive_key(key_inner, is_container=False) or (
      norm_k not in _COOKIE_DIAG_KEYS
      and norm_k not in _COOKIE_DIAG_SAFE_KEYS
      and norm_k not in _SAFE_DIAGNOSTIC_SCALAR_KEYS
      and norm_k not in _COOKIE_COLON_DIAG_EXTRA_KEYS
  ):
    return (kv_end, False)
  if val_q_end == kv_end:
    val_inner = _extract_quoted_cookie_inner(text, val_p, val_q_end)
    if val_inner is None or not val_inner:
      return (kv_end, False)
  else:
    raw_v = text[val_p:kv_end].strip()
    if any(c in ('"', "'", "=", "{", "[", "(") for c in raw_v):
      return (kv_end, False)
    val_inner = raw_v
  extra_words = [
      w
      for chunk in val_inner.replace(",", " ").replace(";", " ").split()
      if (w := chunk.strip(".,!?()[]{}\"'"))
  ]
  is_safe_v = (
      _CRITICAL_ERROR_MARKERS_RE.fullmatch(val_inner) is not None
      or _is_safe_cookie_diag_str(
          val_inner, _depth=_depth, _cookie_depth=_cookie_depth
      )
      or _is_lower_cookie_diag_str(
          val_inner, _depth=_depth, _cookie_depth=_cookie_depth
      )
      or (
          val_inner.isascii()
          and val_inner.isdigit()
          and len(val_inner) == 3
          and 100 <= int(val_inner) <= 599
      )
      or _is_safe_cookie_diag_error_code(val_inner)
      or (
          norm_k in _COOKIE_COLON_DIAG_EXTRA_KEYS
          and not any(
              c in ('"', "\\", "=", ";", "{", "[", "(") for c in val_inner
          )
          and (
              "'" not in val_inner
              or _has_only_cookie_prose_apostrophes(val_inner)
          )
          and bool(extra_words)
          and all(
              not _is_opaque_or_unclosed_quoted_cookie_tok(
                  w, opaque_tok_cache=opaque_tok_cache
              )
              and not _is_opaque_nameless_cookie_token(
                  w, opaque_tok_cache=opaque_tok_cache
              )
              and not is_sensitive_key(w, is_container=False)
              for w in extra_words
          )
          and not _has_suspicious_cookie_diag_content(val_inner)
          and _scrub_text_at_depth(
              val_inner, _depth=_depth + 1, _cookie_depth=_cookie_depth + 1
          )
          == val_inner
      )
  )
  return (kv_end, is_safe_v)


def _glued_quote_mid_continues(
    text: str,
    after_q: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> bool:
  """Returns True when a glued quote at ``after_q`` continues a cookie."""
  if not _is_glued_quote_secret_start(
      text,
      after_q,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
  ):
    return False
  glued_mid = _scan_cookie_mid_segment(
      text,
      after_q,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      from_semi=True,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      mid_seg_cache=mid_seg_cache,
      edq_memo=edq_memo,
      line_last_edq=line_last_edq,
      opaque_tok_cache=opaque_tok_cache,
  )
  if glued_mid is None:
    return False
  return _cookie_chain_continues(
      text,
      after_q,
      "D" if glued_mid[0] == "DIAG" else "B",
      node_end=glued_mid[1],
      is_set_cookie=is_set_cookie,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      from_semi=True,
      allow_eol_after_cont=True,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=diag_cont_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  )


def _scan_cookie_quoted_cont_end(
    text: str,
    pos: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    cache: dict[tuple[int, bool], int | None] | None = None,
    from_semi: bool = False,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> int | None:
  """Scans a quoted cookie continuation token ending at ``;`` or ``,``."""
  if cache is not None and (pos, from_semi) in cache:
    return cache[(pos, from_semi)]
  if pos >= len(text):
    if cache is not None:
      cache[(pos, from_semi)] = None
    return None
  end_q = _scan_cookie_quoted_token_end(
      text,
      pos,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
  )
  if end_q is None:
    if cache is not None:
      cache[(pos, from_semi)] = None
    return None
  ok = _cookie_chain_continues(
      text,
      pos,
      "Q",
      node_end=end_q,
      is_set_cookie=is_set_cookie,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      from_semi=from_semi,
      allow_eol_after_cont=True,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=diag_cont_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  )
  if not ok and _glued_quote_mid_continues(
      text,
      end_q,
      is_set_cookie=is_set_cookie,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=diag_cont_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  ):
    ok = True
  res = end_q if ok else None
  if cache is not None:
    cache[(pos, from_semi)] = res
  return res


def _extract_quoted_cookie_inner(
    text: str, q_start: int, q_end: int
) -> str | None:
  """Extracts the unquoted interior of a quoted cookie token."""
  if q_end - q_start < 2:
    return None
  lbs = _odd_escaped_dq_lead_bs(text, q_start)
  open_len = lbs + 1 if lbs > 0 else 1
  close_bs = _count_backslashes_ending_at(text, q_end - 2)
  close_len = close_bs + 1
  if q_end - q_start < open_len + close_len:
    return None
  return text[q_start + open_len : q_end - close_len]


def _is_single_token_quoted(text: str, q_start: int, q_end: int) -> bool:
  """Returns True when a quoted token has non-empty interior without spaces."""
  inner = _extract_quoted_cookie_inner(text, q_start, q_end)
  return bool(inner) and not any(c.isspace() for c in inner)


def _is_quoted_cookie_diag_token(
    text: str,
    q_start: int,
    q_end: int,
    *,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> bool:
  """Returns True when a quoted Cookie token is a clean diagnostic marker."""
  inner = _extract_quoted_cookie_inner(text, q_start, q_end)
  return inner is not None and _is_safe_cookie_diag_str(
      inner, _depth=_depth, _cookie_depth=_cookie_depth
  )


def _scan_cookie_leading_quoted_end(
    text: str,
    pos: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    cache: dict[tuple[int, bool], int | None] | None = None,
    ext_flag_cache: dict[tuple[int, int, bool], bool] | None = None,
    cont_cache: (
        dict[tuple[int, bool], tuple[int, str | None] | None] | None
    ) = None,
    chain_cache: CookieChainCache | None = None,
    cont_end_fn: Callable[[int], int | None] | None = None,
    _depth: int = 0,
    _cookie_depth: int = 0,
    non_prose_cache: dict[tuple[int, int, bool], bool] | None = None,
    scrubbed_cont_cache: (
        dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
    ) = None,
    diag_cont_cache: (
        dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
    ) = None,
    line_last_edq: int | None = None,
    edq_memo: CookieEdqMemo | None = None,
    mid_seg_cache: CookieMidSegCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
) -> int | None:
  """Scans a leading quoted cookie token followed by a cookie continuation."""
  del cache, ext_flag_cache, cont_cache
  end_q = _scan_cookie_quoted_token_end(
      text,
      pos,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
  )
  if end_q is None:
    colon_kv = _scan_cookie_quoted_colon_kv_end(
        text,
        pos,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
        opaque_tok_cache=opaque_tok_cache,
    )
    if colon_kv is None:
      return None
    kv_end, is_diag_kv = colon_kv
    _, c_semi, c_comma = _advance_cookie_sep(
        text,
        kv_end,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    if not (c_semi or c_comma):
      return None
    if _cookie_chain_continues(
        text,
        pos,
        "D" if is_diag_kv else "B",
        node_end=kv_end,
        is_set_cookie=is_set_cookie,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        from_semi=False,
        allow_eol_after_cont=False,
        chain_cache=chain_cache,
        cont_end_fn=cont_end_fn,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        non_prose_cache=non_prose_cache,
        scrubbed_cont_cache=scrubbed_cont_cache,
        diag_cont_cache=diag_cont_cache,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
        mid_seg_cache=mid_seg_cache,
        opaque_tok_cache=opaque_tok_cache,
        opaque_tok_end_cache=opaque_tok_end_cache,
    ):
      return kv_end
    return None
  is_diag_lead_q = _is_valid_after_cookie_quote(
      text, end_q, in_escaped_json=in_escaped_json
  ) and _is_quoted_cookie_diag_token(
      text, pos, end_q, _depth=_depth, _cookie_depth=_cookie_depth
  )
  allow_eol_lead_q = not is_diag_lead_q
  _, saw_semi, saw_comma = _advance_cookie_sep(
      text,
      end_q,
      in_escaped_json=in_escaped_json,
      allow_comma=True,
      allow_bs=True,
  )
  if not (saw_semi or saw_comma):
    after_q = _skip_cookie_hws(text, end_q, in_escaped_json=in_escaped_json)
    if not _has_no_sep_after_quoted_at(
        text,
        after_q,
        glued_after_q=(after_q == end_q),
        is_set_cookie=is_set_cookie,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
        allow_eol_after_cont=allow_eol_lead_q,
        chain_cache=chain_cache,
        cont_end_fn=cont_end_fn,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        non_prose_cache=non_prose_cache,
        scrubbed_cont_cache=scrubbed_cont_cache,
        diag_cont_cache=diag_cont_cache,
        line_last_edq=line_last_edq,
        edq_memo=edq_memo,
        mid_seg_cache=mid_seg_cache,
        opaque_tok_cache=opaque_tok_cache,
        opaque_tok_end_cache=opaque_tok_end_cache,
    ):
      return None
  if _cookie_chain_continues(
      text,
      pos,
      "Q",
      node_end=end_q,
      is_set_cookie=is_set_cookie,
      in_escaped_json=in_escaped_json,
      has_unclosed_sq=has_unclosed_sq,
      has_unclosed_dq=has_unclosed_dq,
      allow_eol_after_cont=allow_eol_lead_q,
      chain_cache=chain_cache,
      cont_end_fn=cont_end_fn,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
      non_prose_cache=non_prose_cache,
      scrubbed_cont_cache=scrubbed_cont_cache,
      diag_cont_cache=diag_cont_cache,
      line_last_edq=line_last_edq,
      edq_memo=edq_memo,
      mid_seg_cache=mid_seg_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
  ):
    return end_q
  if (
      not (saw_semi or saw_comma)
      and after_q == end_q
      and _glued_quote_mid_continues(
          text,
          after_q,
          is_set_cookie=is_set_cookie,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
          chain_cache=chain_cache,
          cont_end_fn=cont_end_fn,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          non_prose_cache=non_prose_cache,
          scrubbed_cont_cache=scrubbed_cont_cache,
          diag_cont_cache=diag_cont_cache,
          line_last_edq=line_last_edq,
          edq_memo=edq_memo,
          mid_seg_cache=mid_seg_cache,
          opaque_tok_cache=opaque_tok_cache,
          opaque_tok_end_cache=opaque_tok_end_cache,
      )
  ):
    return end_q
  return None


def _is_compact_unclosed_comma_semi(
    text: str,
    pos: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    has_unclosed_paren: bool = False,
    has_unclosed_sq: bool = False,
    has_unclosed_dq: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    cont_end_fn: Callable[[int], int | None] | None = None,
) -> bool:
  """Returns True when unclosed quote after ``,`` reaches ``;`` compactly."""
  del has_unclosed_sq, has_unclosed_dq
  n = len(text)
  p = pos
  while p < n:
    ch = text[p]
    if ch == ";":
      if p == pos:
        return False
      after_semi, _, _ = _advance_cookie_sep(
          text,
          p,
          in_escaped_json=in_escaped_json,
          allow_comma=False,
          allow_bs=True,
      )
      if (
          _starts_cookie_eq_pair(text, after_semi)
          and _scan_cookie_diag_kv_end(
              text, after_semi, in_escaped_json=in_escaped_json
          )
          is None
      ):
        return True
      cur = after_semi
      while cur < n:
        diag_kv_end = _scan_cookie_diag_kv_end(
            text, cur, in_escaped_json=in_escaped_json
        )
        if diag_kv_end is not None:
          q = diag_kv_end
        else:
          diag_cont = _scan_cookie_diag_container_end(
              text,
              cur,
              in_escaped_json=in_escaped_json,
              cont_end_fn=cont_end_fn,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          if diag_cont is not None:
            q = diag_cont[0]
          else:
            k = _scan_cookie_bare_token(
                text, cur, in_escaped_json=in_escaped_json
            )
            if k <= cur:
              return False
            d_end = _scan_cookie_diag_non_eq_end(text, text[cur:k], k)
            if d_end is not None:
              q = d_end
            else:
              tok_low = text[cur:k].lower()
              if not (
                  k < n
                  and (
                      text[k] in ("=", ":")
                      or _COOKIE_KV_CONN_RE.match(text, k) is not None
                  )
              ) and (
                  tok_low in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
                  or (is_set_cookie and tok_low in _SET_COOKIE_BOOL_ATTRS)
              ):
                q = k
              else:
                return False
        nxt, saw_semi, _ = _advance_cookie_sep(
            text,
            q,
            in_escaped_json=in_escaped_json,
            allow_comma=False,
            allow_bs=True,
        )
        if not saw_semi or nxt <= cur or nxt >= n:
          return False
        if (
            _starts_cookie_eq_pair(text, nxt)
            and _scan_cookie_diag_kv_end(
                text, nxt, in_escaped_json=in_escaped_json
            )
            is None
        ):
          return True
        cur = nxt
      return False
    if (
        ch.isspace()
        or ch in ("]", "}", '"')
        or (ch == ")" and has_unclosed_paren)
    ):
      return False
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and p + bs < n:
        esc_ch = text[p + bs]
        if esc_ch in ("t", "r", "n") or (in_escaped_json and esc_ch == '"'):
          return False
      p += bs
      continue
    p += 1
  return False


def _cookie_header_line_context(
    text: str, pos: int, *, in_escaped_json: bool = False
) -> tuple[bool, bool, bool]:
  """Returns ``(has_unclosed_paren, has_unclosed_sq, has_unclosed_dq)``."""
  colon_p = text.rfind(":", max(0, pos - 64), pos)
  if colon_p < 0:
    colon_p = pos
  lb_start = max(0, colon_p - 256)
  nl_idx = max(
      text.rfind("\n", lb_start, colon_p),
      text.rfind("\r", lb_start, colon_p),
  )
  if nl_idx >= 0:
    lb_start = nl_idx + 1
  if lb_start > 0 and text[lb_start - 1] not in ("\n", "\r"):
    align_lim = max(0, lb_start - 64)
    if nl_idx >= 0:
      align_lim = max(align_lim, nl_idx + 1)
    while lb_start > align_lim and text[lb_start - 1] not in (
        " ",
        "\t",
        ";",
        ",",
    ):
      lb_start -= 1
  paren_bal = 0
  in_sq = False
  in_dq = False
  idx = lb_start
  while idx < colon_p:
    c = text[idx]
    if c == "\\":
      if in_escaped_json:
        bs = 0
        while idx + bs < colon_p and text[idx + bs] == "\\":
          bs += 1
        if bs % 2 == 1 and idx + bs < colon_p:
          esc_ch = text[idx + bs]
          if esc_ch in ("n", "r"):
            paren_bal = 0
            in_sq = False
            in_dq = False
            idx += bs + 1
            continue
          if esc_ch == '"' and bs == 1 and not in_sq:
            in_dq = not in_dq
            idx += 2
            continue
        idx += bs + (1 if bs % 2 == 1 else 0)
        continue
      idx += 2
      continue
    if in_escaped_json and c == '"':
      paren_bal = 0
      in_sq = False
      in_dq = False
    elif c == "(" and not in_sq and not in_dq:
      paren_bal += 1
    elif c == ")" and not in_sq and not in_dq:
      if paren_bal > 0:
        paren_bal -= 1
    elif c == "'" and not in_dq:
      if in_sq:
        in_sq = False
      elif not (
          idx > lb_start
          and idx + 1 < colon_p
          and text[idx - 1].isalnum()
          and text[idx + 1].isalnum()
      ):
        in_sq = True
    elif c == '"' and not in_sq:
      in_dq = not in_dq
    idx += 1
  return paren_bal > 0, in_sq, in_dq


def _consume_cookie_header_value(
    text: str,
    pos: int,
    *,
    is_set_cookie: bool = False,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
    edq_memo: CookieEdqMemo | None = None,
    shared_mid_seg_cache: CookieMidSegCache | None = None,
    shared_chain_cache: CookieChainCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
    precomputed_lead_q_end: int | None = None,
    shared_line_ctx: tuple[bool, bool, bool] | None = None,
) -> tuple[int, str] | None:
  """Consumes a single-line ``;``-separated Cookie header value in O(N)."""
  n = len(text)
  has_unclosed_paren, has_unclosed_sq, has_unclosed_dq = (
      shared_line_ctx
      if shared_line_ctx is not None
      else _cookie_header_line_context(
          text, pos, in_escaped_json=in_escaped_json
      )
  )

  local_edq_memo = edq_memo if edq_memo is not None else {}
  mid_seg_cache: CookieMidSegCache = (
      shared_mid_seg_cache if shared_mid_seg_cache is not None else {}
  )
  quoted_cont_cache: dict[tuple[int, bool], int | None] = {}
  ext_flag_cache: dict[tuple[int, int, bool], bool] = {}
  cont_lead_cache: dict[tuple[int, bool], tuple[int, str | None] | None] = {}
  diag_cont_cache: dict[
      tuple[int, bool, bool], tuple[int, str | None] | None
  ] = {}
  chain_cache: CookieChainCache = (
      shared_chain_cache
      if (
          shared_chain_cache is not None
          and not (has_unclosed_paren or has_unclosed_sq or has_unclosed_dq)
      )
      else {}
  )
  non_prose_cache: dict[tuple[int, int, bool], bool] = {}
  safe_crit_cache: dict[Any, bool] = {}
  scrubbed_cont_cache: dict[
      tuple[int, int, bool], tuple[str, str, str | None]
  ] = {}
  paren_bal_data: tuple[list[int], list[int]] | None = None
  can_recurse = (
      _cookie_depth < _MAX_COOKIE_CONT_DEPTH
      and _depth < _MAX_EMBEDDED_JSON_DEPTH
  )
  no_edq_until: dict[int, int] = {}
  no_dq_until = 0
  no_sq_until = 0
  cookie_line_eol: int | None = None

  def _cookie_line_eol() -> int:
    nonlocal cookie_line_eol
    if cookie_line_eol is None:
      eol = n
      for nl_ch in ("\n", "\r", "\u2028", "\u2029"):
        nl = text.find(nl_ch, pos)
        if nl >= 0:
          eol = min(eol, nl)
      cookie_line_eol = eol
    return cookie_line_eol

  line_end = _cookie_line_eol()
  line_len = max(1, line_end - pos)
  failed_cont_budget = [max(16384, min(65536, 4 * line_len))]
  bare_cont_meta_cache: dict[int, tuple[int | None, int, bool]] = {}
  line_cont_map: dict[int, int] | None = None
  outer_paren_after_eol: bool | None = None

  def _ensure_line_cont_map() -> dict[int, int]:
    nonlocal line_cont_map
    if line_cont_map is None:
      line_cont_map = _build_cookie_line_container_map(
          text,
          pos,
          line_end,
          esc_quote_mode=in_escaped_json,
          max_len=65536,
      )
    return line_cont_map

  def _lookup_cont_end_from_map(idx: int) -> tuple[int | None, int, bool]:
    res = _ensure_line_cont_map().get(idx)
    if res is not None:
      esc_mode = in_escaped_json or _is_local_edq_cookie_container(
          text[idx:res]
      )
      return (res, idx, esc_mode)
    if idx < line_end:
      closer = {"{": "}", "[": "]", "(": ")"}.get(text[idx])
      if (
          closer is not None
          and text.find(closer, idx + 1, min(line_end, idx + 1024)) != -1
      ):
        return _find_cookie_diag_container_end(
            text,
            idx,
            max_len=1024,
            max_depth=8,
            esc_quote_mode=in_escaped_json,
            edq_memo=local_edq_memo,
        )
    return (None, idx, in_escaped_json)

  def _ensure_paren_balance() -> tuple[list[int], list[int]]:
    nonlocal paren_bal_data
    if paren_bal_data is None:
      paren_bal_data = _build_cookie_paren_balance(
          text,
          pos,
          line_end,
          esc_quote_mode=in_escaped_json,
      )
    return paren_bal_data

  def _outer_paren_closes_after_eol() -> bool:
    nonlocal outer_paren_after_eol
    if outer_paren_after_eol is not None:
      return outer_paren_after_eol
    bal_prefix, _ = _ensure_paren_balance()
    eol_off = pos + len(bal_prefix) - 1
    if eol_off >= n or (in_escaped_json and text[eol_off] == '"'):
      outer_paren_after_eol = False
      return False
    scan_limit = min(n, eol_off + 4096)
    cur = eol_off
    bal = 0
    qch: str | None = None
    while cur < scan_limit:
      ch = text[cur]
      if ch in ("\n", "\r"):
        qch = None
        cur += 1
        continue
      if ch == "\\":
        bs = 0
        while cur + bs < scan_limit and text[cur + bs] == "\\":
          bs += 1
        nxt = text[cur + bs] if cur + bs < scan_limit else ""
        if bs % 2 == 1 and nxt in ("n", "r"):
          qch = None
          cur += bs + 1
          continue
        if bs % 2 == 1 and nxt == '"' and qch != "'":
          if bs == 1:
            if qch is None:
              qch = '\\"'
            elif qch == '\\"':
              qch = None
          cur += bs + 1
          continue
        if bs % 2 == 1 and nxt == "'":
          cur += bs + 1
          continue
        cur += bs
        continue
      if qch is None:
        if in_escaped_json and ch == '"':
          break
        if ch == '"':
          qch = '"'
        elif ch == "'" and not _is_cookie_apostrophe(
            text, cur, eol_off, scan_limit, closing=False
        ):
          qch = "'"
        elif ch == "(":
          bal += 1
        elif ch == ")":
          bal -= 1
          if bal < 0:
            outer_paren_after_eol = True
            return True
      elif qch == '"':
        if ch == '"':
          qch = None
      elif qch == "'":
        if ch == "'" and not _is_cookie_apostrophe(
            text, cur, eol_off, scan_limit, closing=True
        ):
          qch = None
      elif qch == '\\"':
        if in_escaped_json and ch == '"':
          break
      cur += 1
    outer_paren_after_eol = False
    return False

  def _paren_c_end_safe(
      open_pos: int,
      c_end: int | None,
      *,
      require_semi: bool = False,
  ) -> int | None:
    if (
        c_end is None
        or not has_unclosed_paren
        or open_pos >= n
        or text[open_pos] != "("
    ):
      return c_end
    _, adv_semi, adv_comma = _advance_cookie_sep(
        text,
        c_end,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    if adv_semi or adv_comma:
      return c_end
    if require_semi and ";" not in text[open_pos:c_end]:
      return c_end
    if _outer_paren_closes_after_eol():
      return c_end
    bal_prefix, bal_suffix_min = _ensure_paren_balance()
    start_rel = open_pos - pos
    end_rel = c_end - pos
    if (
        start_rel < 0
        or start_rel >= len(bal_prefix)
        or end_rel < 0
        or end_rel >= len(bal_prefix)
        or bal_suffix_min[end_rel] >= bal_prefix[start_rel]
    ):
      return None
    return c_end

  def _find_bare_cont_end_meta(idx: int) -> tuple[int | None, int, bool]:
    if line_cont_map is not None:
      if idx not in bare_cont_meta_cache:
        bare_cont_meta_cache[idx] = _lookup_cont_end_from_map(idx)
      return bare_cont_meta_cache[idx]
    if idx not in bare_cont_meta_cache:
      meta = _find_cookie_diag_container_end(
          text,
          idx,
          max_len=65536,
          esc_quote_mode=in_escaped_json,
          failed_budget=failed_cont_budget,
          edq_memo=local_edq_memo,
      )
      if meta[0] is None and failed_cont_budget[0] <= 0:
        map_meta = _lookup_cont_end_from_map(idx)
        if map_meta[0] is not None:
          meta = map_meta
        else:
          meta = (None, max(meta[1], map_meta[1]), map_meta[2])
      bare_cont_meta_cache[idx] = meta
    return bare_cont_meta_cache[idx]

  def _find_bare_cont_end(idx: int) -> int | None:
    return _find_bare_cont_end_meta(idx)[0]

  def _scan_closed_cookie_edq_end(bs_pos: int, lbs: int) -> int | None:
    close_mod, _, _ = _escaped_quote_mod_and_period(lbs)
    if bs_pos < no_edq_until.get(close_mod, 0):
      return None
    end_q = _scan_same_line_escaped_dq_end(text, bs_pos + lbs - 1, lead_bs=lbs)[
        0
    ]
    if end_q is None:
      no_edq_until[close_mod] = max(
          no_edq_until.get(close_mod, 0), _cookie_line_eol()
      )
    return end_q

  def _scan_closed_cookie_quote_end(q_pos: int) -> int | None:
    nonlocal no_dq_until, no_sq_until
    qch = text[q_pos]
    if qch == '"' and q_pos < no_dq_until:
      return None
    if qch == "'" and q_pos < no_sq_until:
      return None
    end_q = _scan_same_line_quote_end(
        text, q_pos, in_escaped_json=in_escaped_json
    )
    if end_q is None:
      if qch == '"':
        no_dq_until = max(no_dq_until, _cookie_line_eol())
      elif qch == "'":
        no_sq_until = max(no_sq_until, _cookie_line_eol())
    return end_q

  def _consume_rhs_quote_suffix(suffix_start: int) -> tuple[int, bool]:
    cur = suffix_start
    while (
        cur < n
        and not text[cur].isspace()
        and text[cur] not in ";,)}]\r\n\"'({["
    ):
      if text[cur] == "\\":
        bs = 0
        while cur + bs < n and text[cur + bs] == "\\":
          bs += 1
        if cur + bs < n and text[cur + bs] in ("t", "r", "n") and bs % 2 == 1:
          cur += bs - 1
          break
        if cur + bs < n and text[cur + bs] == '"':
          if bs % 2 == 1:
            break
          cur += bs
          break
        if cur + bs < n and text[cur + bs] == "'":
          if bs % 2 == 1 and not in_escaped_json:
            cur += bs + 1
            continue
          cur += bs
          break
        cur += bs
        continue
      cur += 1
    if cur > suffix_start and (
        cur >= n
        or text[cur].isspace()
        or text[cur] in ";,)}]\r\n({["
        or (in_escaped_json and text[cur] == '"')
        or _is_cookie_header_end(text, cur, in_escaped_json=in_escaped_json)
    ):
      while cur > suffix_start and text[cur - 1] in ".!?":
        cur -= 1
    has_glued_q = _is_glued_quote_secret_start(
        text,
        cur,
        in_escaped_json=in_escaped_json,
        has_unclosed_sq=has_unclosed_sq,
        has_unclosed_dq=has_unclosed_dq,
    )
    return cur, has_glued_q

  p_start = _skip_cookie_hws(text, pos, in_escaped_json=in_escaped_json)
  prev_sep_was_semi = False
  if p_start < n and text[p_start] == ",":
    probe_c, saw_semi_c, _ = _advance_cookie_sep(
        text,
        p_start,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    if saw_semi_c or "\\" in text[p_start:probe_c]:
      p = probe_c
      prev_sep_was_semi = saw_semi_c
    else:
      probe_c_bs = _skip_cookie_benign_bs_runs(
          text, probe_c, in_escaped_json=in_escaped_json
      )
      if probe_c_bs > probe_c and (
          _starts_cookie_eq_pair(text, probe_c_bs)
          or _starts_cookie_diag_non_eq_at(
              text, probe_c_bs, in_escaped_json=in_escaped_json
          )
          or _scan_cookie_leading_container(
              text,
              probe_c_bs,
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              cache=quoted_cont_cache,
              ext_flag_cache=ext_flag_cache,
              cont_cache=cont_lead_cache,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          is not None
          or _scan_cookie_quoted_cont_end(
              text,
              probe_c_bs,
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              cache=quoted_cont_cache,
              from_semi=saw_semi_c,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          is not None
      ):
        p = probe_c_bs
      else:
        p = p_start
  else:
    p, saw_semi_lead, _ = _advance_cookie_sep(
        text,
        p_start,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    prev_sep_was_semi = saw_semi_lead
  cand0 = _skip_cookie_benign_bs_runs(text, p, in_escaped_json=in_escaped_json)
  if cand0 > p and (
      _starts_cookie_eq_pair(text, cand0)
      or _starts_cookie_diag_non_eq_at(
          text, cand0, in_escaped_json=in_escaped_json
      )
      or _scan_cookie_leading_container(
          text,
          cand0,
          is_set_cookie=is_set_cookie,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
          cache=quoted_cont_cache,
          ext_flag_cache=ext_flag_cache,
          cont_cache=cont_lead_cache,
          chain_cache=chain_cache,
          cont_end_fn=_find_bare_cont_end,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          non_prose_cache=non_prose_cache,
          scrubbed_cont_cache=scrubbed_cont_cache,
          diag_cont_cache=diag_cont_cache,
          edq_memo=local_edq_memo,
          mid_seg_cache=mid_seg_cache,
      )
      is not None
      or _scan_cookie_quoted_cont_end(
          text,
          cand0,
          is_set_cookie=is_set_cookie,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=has_unclosed_sq,
          has_unclosed_dq=has_unclosed_dq,
          cache=quoted_cont_cache,
          from_semi=prev_sep_was_semi,
          chain_cache=chain_cache,
          cont_end_fn=_find_bare_cont_end,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          non_prose_cache=non_prose_cache,
          scrubbed_cont_cache=scrubbed_cont_cache,
          diag_cont_cache=diag_cont_cache,
          edq_memo=local_edq_memo,
          mid_seg_cache=mid_seg_cache,
      )
      is not None
  ):
    p = cand0
  saw_lead_sep = p > pos
  last_end = pos
  found_pair = False
  seen_eq_pair = False
  saw_leading_diag = False
  saw_quoted_pair = False
  no_semi_until = 0
  spans: list[list[Any]] = []
  cur_open = False
  quoted_from_semi = False
  prev_no_sep_eol = False
  prev_glued_quote = False

  def _has_cookie_next(idx: int, *, from_semi: bool = True) -> bool:
    probe_idx, adv_semi, adv_comma = _advance_cookie_sep(
        text,
        idx,
        in_escaped_json=in_escaped_json,
        allow_comma=True,
        allow_bs=True,
    )
    if probe_idx < n and _is_nested_cookie_hdr_at(text, probe_idx):
      return False
    effective_from_semi = (
        from_semi
        if (probe_idx == idx or not (adv_semi or adv_comma))
        else adv_semi
    )
    probe_cand = _skip_cookie_benign_bs_runs(
        text, probe_idx, in_escaped_json=in_escaped_json
    )
    if (
        probe_cand > probe_idx
        and probe_cand < n
        and _is_nested_cookie_hdr_at(text, probe_cand)
    ):
      return False
    positions = (
        (probe_idx, probe_cand) if probe_cand > probe_idx else (probe_idx,)
    )
    for cand_idx in positions:
      if _is_nested_cookie_hdr_at(text, cand_idx):
        continue
      if (
          _starts_cookie_eq_pair(text, cand_idx)
          or (
              _starts_cookie_ws_eq_pair(
                  text, cand_idx, in_escaped_json=in_escaped_json
              )
              if (found_pair or saw_leading_diag)
              else _starts_non_status_cookie_ws_eq_pair(
                  text, cand_idx, in_escaped_json=in_escaped_json
              )
          )
          or _starts_cookie_diag_non_eq_at(
              text, cand_idx, in_escaped_json=in_escaped_json
          )
          or (
              (found_pair or saw_leading_diag)
              and _starts_nonempty_nameless_cookie_eq(
                  text, cand_idx, in_escaped_json=in_escaped_json
              )
          )
          or (
              cand_idx < n
              and text[cand_idx] in ("{", "[", "(")
              and _scan_cookie_diag_container_end(
                  text,
                  cand_idx,
                  in_escaped_json=in_escaped_json,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
              )
              is not None
          )
          or _scan_cookie_leading_container(
              text,
              cand_idx,
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              cache=quoted_cont_cache,
              ext_flag_cache=ext_flag_cache,
              cont_cache=cont_lead_cache,
              allow_eol=found_pair or saw_leading_diag,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          is not None
          or (
              (found_pair or saw_leading_diag)
              and _scan_cookie_quoted_cont_end(
                  text,
                  cand_idx,
                  is_set_cookie=is_set_cookie,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  cache=quoted_cont_cache,
                  from_semi=(
                      effective_from_semi or (quoted_from_semi and cur_open)
                  ),
                  chain_cache=chain_cache,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
              is not None
          )
          or (
              is_set_cookie
              and _starts_set_cookie_ext_flag_at(
                  text,
                  cand_idx,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  cache=quoted_cont_cache,
                  ext_flag_cache=ext_flag_cache,
                  cont_cache=cont_lead_cache,
                  allow_eol=found_pair,
                  chain_cache=chain_cache,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
          )
          or (
              (found_pair or saw_leading_diag)
              and not effective_from_semi
              and (
                  colon_nxt := _scan_cookie_quoted_colon_kv_end(
                      text,
                      cand_idx,
                      in_escaped_json=in_escaped_json,
                      has_unclosed_sq=has_unclosed_sq,
                      has_unclosed_dq=has_unclosed_dq,
                      _depth=_depth,
                      _cookie_depth=_cookie_depth,
                      edq_memo=local_edq_memo,
                      opaque_tok_cache=opaque_tok_cache,
                  )
              )
              is not None
              and (
                  (
                      colon_nxt[1]
                      and _advance_cookie_sep(
                          text,
                          colon_nxt[0],
                          in_escaped_json=in_escaped_json,
                          allow_comma=True,
                          allow_bs=True,
                      )[1]
                      and _cookie_chain_continues(
                          text,
                          cand_idx,
                          "D",
                          node_end=colon_nxt[0],
                          is_set_cookie=is_set_cookie,
                          in_escaped_json=in_escaped_json,
                          has_unclosed_sq=has_unclosed_sq,
                          has_unclosed_dq=has_unclosed_dq,
                          from_semi=False,
                          allow_eol_after_cont=False,
                          chain_cache=chain_cache,
                          cont_end_fn=_find_bare_cont_end,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          non_prose_cache=non_prose_cache,
                          scrubbed_cont_cache=scrubbed_cont_cache,
                          diag_cont_cache=diag_cont_cache,
                          edq_memo=local_edq_memo,
                          mid_seg_cache=mid_seg_cache,
                          opaque_tok_cache=opaque_tok_cache,
                          opaque_tok_end_cache=opaque_tok_end_cache,
                      )
                  )
                  or (
                      not colon_nxt[1]
                      and _cookie_chain_continues(
                          text,
                          cand_idx,
                          "B",
                          node_end=colon_nxt[0],
                          is_set_cookie=is_set_cookie,
                          in_escaped_json=in_escaped_json,
                          has_unclosed_sq=has_unclosed_sq,
                          has_unclosed_dq=has_unclosed_dq,
                          from_semi=False,
                          allow_eol_after_cont=found_pair,
                          chain_cache=chain_cache,
                          cont_end_fn=_find_bare_cont_end,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          non_prose_cache=non_prose_cache,
                          scrubbed_cont_cache=scrubbed_cont_cache,
                          diag_cont_cache=diag_cont_cache,
                          edq_memo=local_edq_memo,
                          mid_seg_cache=mid_seg_cache,
                          opaque_tok_cache=opaque_tok_cache,
                          opaque_tok_end_cache=opaque_tok_end_cache,
                      )
                  )
              )
          )
          or (
              (found_pair or saw_leading_diag)
              and _cookie_chain_continues(
                  text,
                  cand_idx,
                  "D",
                  is_set_cookie=is_set_cookie,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  from_semi=effective_from_semi,
                  allow_eol_after_cont=found_pair,
                  chain_cache=chain_cache,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
          )
          or (
              (found_pair or saw_leading_diag)
              and _cookie_chain_continues(
                  text,
                  cand_idx,
                  "M",
                  is_set_cookie=is_set_cookie,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  from_semi=effective_from_semi,
                  allow_eol_after_cont=found_pair,
                  chain_cache=chain_cache,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
          )
      ):
        return True
    return False

  def _is_mid_cookie_diag_paren(inner: str) -> bool:
    """Returns True when mid-value ``(...)`` is non-sensitive detail."""
    return _is_cookie_diag_container_prose(
        inner, _depth=_depth, _cookie_depth=_cookie_depth
    )

  while p < n:
    if p > pos and _is_nested_cookie_hdr_at(text, p):
      break
    stop_cookie_loop = False
    attached_diag_end: int | None = None
    skipped_diag = False
    bare_eq_consumed = False
    consumed_container = False
    consumed_diag = False
    consumed_quoted = False
    redacted_lead_cont = False
    had_ws_eq = False
    pair_start = p
    while p < n:
      m = _COOKIE_NAME_SCAN_RE.match(text, p)
      if m is not None:
        p = m.end()
        if p >= n:
          break
      if text[p] != "\\":
        break
      probe_bs = _skip_cookie_benign_bs_runs(
          text, p, in_escaped_json=in_escaped_json
      )
      if probe_bs > p and (
          (probe_bs < n and text[probe_bs] in (",", ";"))
          or _is_cookie_header_end(
              text, probe_bs, in_escaped_json=in_escaped_json
          )
      ):
        break
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if (
          p + bs < n
          and (
              text[p + bs] in ("t", "r", "n")
              or ((in_escaped_json or p == pair_start) and text[p + bs] == '"')
          )
          and bs % 2 == 1
      ):
        if p > pair_start or text[p + bs] != '"':
          p += bs - 1
        break
      p += bs
    pair_name = text[pair_start:p]
    has_name = p > pair_start
    has_eq = p < n and text[p] == "="
    if not has_eq and has_name:
      eq_cand = _skip_cookie_hws(
          text, p, in_escaped_json=in_escaped_json, allow_eq_ls=True
      )
      if eq_cand > p and eq_cand < n and text[eq_cand] == "=":
        if found_pair or saw_leading_diag:
          p = eq_cand
          has_eq = True
          had_ws_eq = True
        else:
          rhs_cand = _skip_cookie_hws(
              text,
              eq_cand + 1,
              in_escaped_json=in_escaped_json,
              allow_eq_ls=True,
          )
          rhs_end: int | None = None
          rhs_is_quoted = False
          if (
              rhs_cand < n
              and text[rhs_cand] not in (";", ",", ")", "]", "}", "\r", "\n")
              and not (in_escaped_json and text[rhs_cand] == '"')
              and not _is_cookie_header_end(
                  text, rhs_cand, in_escaped_json=in_escaped_json
              )
          ):
            if (
                text[rhs_cand] in ('"', "'")
                or _odd_escaped_dq_lead_bs(text, rhs_cand) > 0
            ):
              rhs_is_quoted = True
              rhs_end = _scan_cookie_quoted_token_end(
                  text,
                  rhs_cand,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
              )
            else:
              rhs_end = _scan_cookie_bare_token(
                  text, rhs_cand, in_escaped_json=in_escaped_json
              )
          if rhs_is_quoted and rhs_end is None:
            p = eq_cand
            has_eq = True
            had_ws_eq = True
          elif rhs_end is not None and rhs_end > rhs_cand:
            adv_eq, adv_eq_semi, adv_eq_comma = _advance_cookie_sep(
                text,
                rhs_end,
                in_escaped_json=in_escaped_json,
                allow_comma=True,
                allow_bs=True,
            )
            adv_eq_bs = _skip_cookie_benign_bs_runs(
                text, adv_eq, in_escaped_json=in_escaped_json
            )
            has_next_after_ws_eq = (adv_eq_semi or adv_eq_comma) and (
                _has_cookie_next(adv_eq, from_semi=adv_eq_semi)
                or (
                    adv_eq_bs > adv_eq
                    and _has_cookie_next(adv_eq_bs, from_semi=adv_eq_semi)
                )
            )
            rhs_tok = text[rhs_cand:rhs_end]
            safe_ws_rhs_end: int | None = None
            rhs_at_seg_end = (
                adv_eq >= n
                or adv_eq_semi
                or adv_eq_comma
                or text[adv_eq] in (")", "]", "}", "\r", "\n")
                or (in_escaped_json and text[adv_eq] == '"')
                or _is_cookie_header_end(
                    text, adv_eq, in_escaped_json=in_escaped_json
                )
                or (
                    adv_eq_bs > adv_eq
                    and (
                        adv_eq_bs >= n
                        or text[adv_eq_bs] in (";", ",", ")", "]", "}")
                        or _is_cookie_header_end(
                            text, adv_eq_bs, in_escaped_json=in_escaped_json
                        )
                    )
                )
            )
            if not rhs_is_quoted and rhs_at_seg_end:
              if _is_safe_leading_ws_eq_status_word(rhs_tok) and (
                  not is_sensitive_key(pair_name, is_container=False)
                  or rhs_tok.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
                  or _CRITICAL_ERROR_MARKERS_RE.fullmatch(rhs_tok) is not None
              ):
                safe_ws_rhs_end = rhs_end
            elif (
                not rhs_is_quoted
                and rhs_end < n
                and (
                    text[rhs_end] in (" ", "\t")
                    or text[rhs_end] in _NON_ASCII_UNICODE_HWS
                )
                and not _is_opaque_nameless_cookie_token(
                    rhs_tok, opaque_tok_cache=opaque_tok_cache
                )
            ):
              m_rhs = _scan_cookie_mid_segment(
                  text,
                  rhs_cand,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  mid_seg_cache=mid_seg_cache,
                  edq_memo=local_edq_memo,
                  opaque_tok_cache=opaque_tok_cache,
              )
              if m_rhs is not None and m_rhs[0] == "DIAG":
                adv_m, adv_m_semi, adv_m_comma = _advance_cookie_sep(
                    text,
                    m_rhs[1],
                    in_escaped_json=in_escaped_json,
                    allow_comma=True,
                    allow_bs=True,
                )
                if (
                    adv_m >= n
                    or adv_m_semi
                    or adv_m_comma
                    or text[adv_m] in (")", "]", "}", "\r", "\n")
                    or (in_escaped_json and text[adv_m] == '"')
                    or _is_cookie_header_end(
                        text, adv_m, in_escaped_json=in_escaped_json
                    )
                ):
                  safe_ws_rhs_end = m_rhs[1]
              if (
                  safe_ws_rhs_end is None
                  and _CRITICAL_ERROR_MARKERS_RE.fullmatch(rhs_tok) is not None
              ):
                probe_end = rhs_end
                trim_end = rhs_end
                while probe_end < min(n, rhs_end + 64):
                  pch = text[probe_end]
                  if pch in (";", ",", ")", "]", "}", "\r", "\n", '"', "'") or (
                      in_escaped_json and pch == '"'
                  ):
                    break
                  if pch == "\\":
                    break
                  if not pch.isspace():
                    trim_end = probe_end + 1
                  probe_end += 1
                rhs_tail = text[rhs_end:trim_end].strip()
                t_words = [
                    w for t in rhs_tail.split() if (w := t.strip(".,!?"))
                ]
                if (
                    1 <= len(t_words) <= 4
                    and all(
                        w.isascii()
                        and w.isalpha()
                        and w.islower()
                        and not is_sensitive_key(w, is_container=False)
                        for w in t_words
                    )
                    and not _has_suspicious_cookie_diag_content(rhs_tail)
                    and _scrub_text_at_depth(
                        rhs_tail,
                        _depth=_depth + 1,
                        _cookie_depth=_cookie_depth + 1,
                    )
                    == rhs_tail
                ):
                  after_cp = _skip_cookie_hws(
                      text, trim_end, in_escaped_json=in_escaped_json
                  )
                  after_cbs = _skip_cookie_benign_bs_runs(
                      text, after_cp, in_escaped_json=in_escaped_json
                  )
                  if (
                      after_cp >= n
                      or text[after_cp] in (";", ",", ")", "]", "}", "\r", "\n")
                      or (in_escaped_json and text[after_cp] == '"')
                      or _is_cookie_header_end(
                          text, after_cp, in_escaped_json=in_escaped_json
                      )
                      or (
                          after_cbs > after_cp
                          and (
                              after_cbs >= n
                              or text[after_cbs]
                              in (";", ",", ")", "]", "}", "\r", "\n")
                              or _is_cookie_header_end(
                                  text,
                                  after_cbs,
                                  in_escaped_json=in_escaped_json,
                              )
                          )
                      )
                  ):
                    safe_ws_rhs_end = trim_end
            if safe_ws_rhs_end is None:
              p = eq_cand
              has_eq = True
              had_ws_eq = True
            else:
              adv_d, adv_d_semi, adv_d_comma = _advance_cookie_sep(
                  text,
                  safe_ws_rhs_end,
                  in_escaped_json=in_escaped_json,
                  allow_comma=True,
                  allow_bs=True,
              )
              adv_d_bs = _skip_cookie_benign_bs_runs(
                  text, adv_d, in_escaped_json=in_escaped_json
              )
              if (adv_d_semi or adv_d_comma) and (
                  _has_cookie_next(adv_d, from_semi=adv_d_semi)
                  or (
                      adv_d_bs > adv_d
                      and _has_cookie_next(adv_d_bs, from_semi=adv_d_semi)
                  )
              ):
                attached_diag_end = safe_ws_rhs_end
    is_esc_dq_start = _odd_escaped_dq_lead_bs(text, pair_start) > 0
    if not has_eq and (not has_name or is_esc_dq_start):
      q_start = pair_start if is_esc_dq_start else p
      use_glued_mid = False
      if prev_glued_quote:
        q_peek = _scan_cookie_quoted_token_end(
            text,
            q_start,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
        )
        use_glued_mid = (
            q_peek is not None
            and q_peek < n
            and (
                text[q_peek] in ('"', "'")
                or _odd_escaped_dq_lead_bs(text, q_peek) > 0
            )
        )
      if (found_pair or saw_lead_sep or saw_leading_diag) and not use_glued_mid:
        q_cont_end = _scan_cookie_quoted_cont_end(
            text,
            q_start,
            is_set_cookie=is_set_cookie,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            cache=quoted_cont_cache,
            from_semi=prev_sep_was_semi or (quoted_from_semi and cur_open),
            chain_cache=chain_cache,
            cont_end_fn=_find_bare_cont_end,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            non_prose_cache=non_prose_cache,
            scrubbed_cont_cache=scrubbed_cont_cache,
            diag_cont_cache=diag_cont_cache,
            edq_memo=local_edq_memo,
            mid_seg_cache=mid_seg_cache,
            opaque_tok_cache=opaque_tok_cache,
            opaque_tok_end_cache=opaque_tok_end_cache,
        )
      elif not spans and not saw_leading_diag:
        q_cont_end = (
            precomputed_lead_q_end
            if q_start == pos and precomputed_lead_q_end is not None
            else _scan_cookie_leading_quoted_end(
                text,
                q_start,
                is_set_cookie=is_set_cookie,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                cache=quoted_cont_cache,
                ext_flag_cache=ext_flag_cache,
                cont_cache=cont_lead_cache,
                chain_cache=chain_cache,
                cont_end_fn=_find_bare_cont_end,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                non_prose_cache=non_prose_cache,
                scrubbed_cont_cache=scrubbed_cont_cache,
                diag_cont_cache=diag_cont_cache,
                edq_memo=local_edq_memo,
                mid_seg_cache=mid_seg_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
            )
        )
      else:
        q_cont_end = None
      if q_cont_end is not None:
        q_tok_end = _scan_cookie_quoted_token_end(
            text,
            q_start,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
        )
        is_single_q_tok = q_tok_end == q_cont_end
        is_diag_tok = False
        if is_single_q_tok:
          is_diag_tok = _is_valid_after_cookie_quote(
              text, q_cont_end, in_escaped_json=in_escaped_json
          ) and _is_quoted_cookie_diag_token(
              text,
              q_start,
              q_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
        else:
          colon_res = _scan_cookie_quoted_colon_kv_end(
              text,
              q_start,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              edq_memo=local_edq_memo,
              opaque_tok_cache=opaque_tok_cache,
          )
          is_diag_tok = colon_res is not None and colon_res[1]
        if is_diag_tok:
          if not found_pair:
            saw_leading_diag = True
          cur_open = False
          quoted_from_semi = False
          p = q_cont_end
          skipped_diag = True
          consumed_diag = True
        else:
          quoted_from_semi = (
              is_single_q_tok
              and _is_single_token_quoted(text, q_start, q_cont_end)
              and (prev_sep_was_semi or (quoted_from_semi and cur_open))
          )
          if not cur_open or spans[-1][2] != "[REDACTED]":
            spans.append(
                [
                    pos if (not spans and not saw_leading_diag) else q_start,
                    q_cont_end,
                    "[REDACTED]",
                ]
            )
            cur_open = True
          else:
            spans[-1][1] = q_cont_end
          found_pair = True
          saw_quoted_pair = True
          last_end = q_cont_end
          p = q_cont_end
          skipped_diag = True
          consumed_quoted = True
      elif (
          not prev_sep_was_semi
          and (found_pair or saw_leading_diag)
          and (
              colon_res := _scan_cookie_quoted_colon_kv_end(
                  text,
                  q_start,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  edq_memo=local_edq_memo,
                  opaque_tok_cache=opaque_tok_cache,
              )
          )
          is not None
      ):
        c_end, c_is_diag = colon_res
        _, c_semi, _ = _advance_cookie_sep(
            text,
            c_end,
            in_escaped_json=in_escaped_json,
            allow_comma=True,
            allow_bs=True,
        )
        chain_c_ok = _cookie_chain_continues(
            text,
            q_start,
            "D" if c_is_diag else "B",
            node_end=c_end,
            is_set_cookie=is_set_cookie,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            from_semi=False,
            allow_eol_after_cont=(found_pair and not c_is_diag),
            chain_cache=chain_cache,
            cont_end_fn=_find_bare_cont_end,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            non_prose_cache=non_prose_cache,
            scrubbed_cont_cache=scrubbed_cont_cache,
            diag_cont_cache=diag_cont_cache,
            edq_memo=local_edq_memo,
            mid_seg_cache=mid_seg_cache,
            opaque_tok_cache=opaque_tok_cache,
            opaque_tok_end_cache=opaque_tok_end_cache,
        )
        if c_is_diag and c_semi and chain_c_ok:
          cur_open = False
          quoted_from_semi = False
          p = c_end
          skipped_diag = True
          consumed_diag = True
        elif (not c_is_diag) and (
            (c_semi and chain_c_ok)
            or (
                chain_c_ok
                and (
                    _has_suspicious_cookie_diag_content(text[q_start:c_end])
                    or _scrub_text_at_depth(
                        text[q_start:c_end],
                        _depth=_depth + 1,
                        _cookie_depth=_cookie_depth + 1,
                    )
                    != text[q_start:c_end]
                )
            )
        ):
          if not cur_open or spans[-1][2] != "[REDACTED]":
            spans.append([q_start, c_end, "[REDACTED]"])
            cur_open = True
          else:
            spans[-1][1] = c_end
          found_pair = True
          saw_quoted_pair = True
          quoted_from_semi = False
          last_end = c_end
          p = c_end
          skipped_diag = True
          consumed_quoted = True
      elif (
          (prev_sep_was_semi or prev_glued_quote)
          and (found_pair or saw_leading_diag)
          and (
              mid_res := _scan_cookie_mid_segment(
                  text,
                  q_start,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  from_semi=prev_sep_was_semi or prev_glued_quote,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  mid_seg_cache=mid_seg_cache,
                  edq_memo=local_edq_memo,
                  opaque_tok_cache=opaque_tok_cache,
              )
          )
          is not None
          and not (
              mid_res[1] == q_start + 1
              and q_start < n
              and text[q_start] in ('"', "'")
          )
          and _cookie_chain_continues(
              text,
              q_start,
              "D" if mid_res[0] == "DIAG" else "B",
              node_end=mid_res[1],
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              from_semi=prev_sep_was_semi or prev_glued_quote,
              allow_eol_after_cont=found_pair or prev_glued_quote,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
      ):
        mid_kind, mid_end = mid_res
        if mid_kind == "DIAG":
          cur_open = False
          quoted_from_semi = False
          p = mid_end
          skipped_diag = True
          consumed_diag = True
        else:
          if not cur_open or spans[-1][2] != "[REDACTED]":
            spans.append(
                [
                    pos if (not spans and not saw_leading_diag) else q_start,
                    mid_end,
                    "[REDACTED]",
                ]
            )
            cur_open = True
          else:
            spans[-1][1] = mid_end
          found_pair = True
          quoted_from_semi = False
          last_end = mid_end
          p = mid_end
          skipped_diag = True
          consumed_quoted = True
      elif (
          (prev_sep_was_semi or prev_glued_quote)
          and (found_pair or saw_leading_diag)
          and (
              mid_r2 := _scan_cookie_mid_segment(
                  text,
                  q_start,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  from_semi=True,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  mid_seg_cache=mid_seg_cache,
                  edq_memo=local_edq_memo,
                  opaque_tok_cache=opaque_tok_cache,
              )
          )
          is not None
          and mid_r2[0] == "REDACT"
          and mid_r2[1] < n
          and text[mid_r2[1]] == ","
          and _is_semi_eol_unclosed_quoted_cookie_seg(
              text[q_start : mid_r2[1]].strip(),
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              opaque_tok_cache=opaque_tok_cache,
          )
      ):
        mid_e2 = mid_r2[1]
        if not cur_open or spans[-1][2] != "[REDACTED]":
          spans.append(
              [
                  pos if (not spans and not saw_leading_diag) else q_start,
                  mid_e2,
                  "[REDACTED]",
              ]
          )
          cur_open = True
        else:
          spans[-1][1] = mid_e2
        found_pair = True
        quoted_from_semi = False
        last_end = mid_e2
        p = mid_e2
        skipped_diag = True
        consumed_quoted = True
      elif found_pair and not has_name and p < n and text[p] in ("{", "[", "("):
        cont_res = _scan_cookie_diag_container_end(
            text,
            p,
            in_escaped_json=in_escaped_json,
            cont_end_fn=_find_bare_cont_end,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            diag_cont_cache=diag_cont_cache,
            edq_memo=local_edq_memo,
        )
        if cont_res is not None:
          consumed_container = True
          cont_end, cont_repl = cont_res
          if cont_repl is None:
            cur_open = False
            quoted_from_semi = False
            p = cont_end
            skipped_diag = True
          else:
            spans.append([p, cont_end, cont_repl])
            cur_open = False
            quoted_from_semi = False
            last_end = cont_end
            p = cont_end
            skipped_diag = True
        else:
          raw_cont_end, fail_stop_pos, esc_quote_mode = (
              _find_bare_cont_end_meta(p)
          )
          orig_cont_end = raw_cont_end
          preserved_mid_cont = False
          red_end = p
          if raw_cont_end is not None:
            inner = text[p + 1 : raw_cont_end - 1]
            is_prose_cont = can_recurse and (
                (
                    (
                        _is_cookie_url_paren(
                            inner, _depth=_depth, _cookie_depth=_cookie_depth
                        )
                        or (
                            '"' not in inner
                            and (
                                "=" not in inner
                                or (
                                    inner.count("=") == 1
                                    and _COOKIE_SAMESITE_ASSIGN_RE.match(
                                        inner.strip()
                                    )
                                    is not None
                                    and _is_safe_samesite_rhs(
                                        inner.split("=", 1)[1].strip(),
                                        _depth=_depth,
                                        _cookie_depth=_cookie_depth,
                                    )
                                )
                            )
                            and _has_only_cookie_prose_apostrophes(inner)
                            and (
                                not _has_suspicious_cookie_diag_content(inner)
                                and not _has_unallowlisted_standalone_cookie_item(
                                    inner
                                )
                                and _COOKIE_LONG_DIGITS_RE.search(inner) is None
                                and not _has_unredacted_cookie_kv_or_repr(
                                    "(" + inner + ")",
                                    inner,
                                    _depth=_depth,
                                    _cookie_depth=_cookie_depth,
                                )
                            )
                        )
                    )
                    or _is_cookie_diag_container_prose(
                        inner, _depth=_depth, _cookie_depth=_cookie_depth
                    )
                )
                if text[p] == "("
                else not _is_cookie_non_prose_container(
                    text,
                    p,
                    raw_cont_end,
                    in_escaped_json=esc_quote_mode,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    non_prose_cache=non_prose_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                )
            )
            is_mixed_crit_prose = (
                can_recurse
                and (not is_prose_cont)
                and any(c.isspace() for c in inner)
                and _is_safe_cookie_crit_container(
                    text[p:raw_cont_end],
                    esc_quote_mode=esc_quote_mode,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    cache_key=(p + 1, raw_cont_end - 1, esc_quote_mode),
                    safe_crit_cache=safe_crit_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                )
                and not _is_cookie_json_dict_or_list(
                    text[p:raw_cont_end], in_escaped_json=esc_quote_mode
                )
            )
            if is_prose_cont or is_mixed_crit_prose:
              adv_e, adv_semi, adv_comma = _advance_cookie_sep(
                  text,
                  raw_cont_end,
                  in_escaped_json=in_escaped_json,
                  allow_comma=True,
                  allow_bs=True,
              )
              adv_cand = _skip_cookie_benign_bs_runs(
                  text, adv_e, in_escaped_json=in_escaped_json
              )
              has_next = False
              if adv_semi or adv_comma:
                has_next = (
                    (
                        adv_cand > adv_e
                        and _has_cookie_next(adv_cand, from_semi=adv_semi)
                    )
                    or (adv_semi and _has_cookie_next(adv_e, from_semi=True))
                    or (adv_comma and _has_cookie_next(adv_e, from_semi=False))
                )
              else:
                no_sep_cands = (
                    (adv_e, adv_cand) if adv_cand > adv_e else (adv_e,)
                )
                adj_pos = (
                    adv_e
                    if adv_e < n and text[adv_e] in ("{", "[", "(")
                    else (
                        adv_cand
                        if adv_cand < n and text[adv_cand] in ("{", "[", "(")
                        else -1
                    )
                )
                if adj_pos >= 0 and _has_cookie_next(adj_pos, from_semi=False):
                  has_next = True
                else:
                  for ns_idx in no_sep_cands:
                    if _is_nested_cookie_hdr_at(text, ns_idx):
                      continue
                    ns_opaque_end = _scan_no_sep_opaque_cookie_tok_end(
                        text,
                        ns_idx,
                        in_escaped_json=in_escaped_json,
                        opaque_tok_cache=opaque_tok_cache,
                        opaque_tok_end_cache=opaque_tok_end_cache,
                    )
                    if (
                        (
                            _starts_cookie_ws_eq_pair(
                                text, ns_idx, in_escaped_json=in_escaped_json
                            )
                            and (
                                ns_idx == raw_cont_end
                                or _scan_cookie_diag_kv_phrase_end(
                                    text,
                                    ns_idx,
                                    in_escaped_json=in_escaped_json,
                                    _depth=_depth,
                                    _cookie_depth=_cookie_depth,
                                )
                                is None
                            )
                        )
                        or _starts_nonempty_nameless_cookie_eq(
                            text, ns_idx, in_escaped_json=in_escaped_json
                        )
                        or _cookie_chain_continues(
                            text,
                            ns_idx,
                            "Q",
                            is_set_cookie=is_set_cookie,
                            in_escaped_json=in_escaped_json,
                            has_unclosed_sq=has_unclosed_sq,
                            has_unclosed_dq=has_unclosed_dq,
                            from_semi=False,
                            allow_eol_after_cont=found_pair,
                            chain_cache=chain_cache,
                            cont_end_fn=_find_bare_cont_end,
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                            non_prose_cache=non_prose_cache,
                            scrubbed_cont_cache=scrubbed_cont_cache,
                            diag_cont_cache=diag_cont_cache,
                            edq_memo=local_edq_memo,
                            mid_seg_cache=mid_seg_cache,
                            opaque_tok_cache=opaque_tok_cache,
                            opaque_tok_end_cache=opaque_tok_end_cache,
                        )
                        or (
                            ns_opaque_end is not None
                            and _cookie_chain_continues(
                                text,
                                ns_idx,
                                "B",
                                node_end=ns_opaque_end,
                                is_set_cookie=is_set_cookie,
                                in_escaped_json=in_escaped_json,
                                has_unclosed_sq=has_unclosed_sq,
                                has_unclosed_dq=has_unclosed_dq,
                                from_semi=found_pair,
                                allow_eol_after_cont=found_pair,
                                chain_cache=chain_cache,
                                cont_end_fn=_find_bare_cont_end,
                                _depth=_depth,
                                _cookie_depth=_cookie_depth,
                                non_prose_cache=non_prose_cache,
                                scrubbed_cont_cache=scrubbed_cont_cache,
                                diag_cont_cache=diag_cont_cache,
                                edq_memo=local_edq_memo,
                                mid_seg_cache=mid_seg_cache,
                                opaque_tok_cache=opaque_tok_cache,
                                opaque_tok_end_cache=opaque_tok_end_cache,
                            )
                        )
                    ):
                      has_next = True
                      break
              if not has_next:
                break
              scrub_res = _scrub_cookie_text_once(
                  inner,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  esc_quote_mode=esc_quote_mode,
                  cache=scrubbed_cont_cache,
                  cache_key=(p + 1, raw_cont_end - 1, esc_quote_mode),
              )
              if scrub_res is None:
                red_end = raw_cont_end
              else:
                _, _, scrubbed_inner = scrub_res
                if scrubbed_inner == inner:
                  cur_open = False
                  quoted_from_semi = False
                  p = raw_cont_end
                  skipped_diag = True
                  preserved_mid_cont = True
                  consumed_container = True
                elif scrubbed_inner is not None and (
                    _CRITICAL_ERROR_MARKERS_RE.search(inner) is not None
                    or _is_cookie_url_paren(
                        inner, _depth=_depth, _cookie_depth=_cookie_depth
                    )
                    or ("://" in inner and text[p] == "[")
                ):
                  spans.append(
                      [
                          p,
                          raw_cont_end,
                          text[p] + scrubbed_inner + text[raw_cont_end - 1],
                      ]
                  )
                  cur_open = False
                  quoted_from_semi = False
                  last_end = raw_cont_end
                  p = raw_cont_end
                  skipped_diag = True
                  preserved_mid_cont = True
                  consumed_container = True
                else:
                  red_end = raw_cont_end
            else:
              safe_end = _paren_c_end_safe(p, orig_cont_end, require_semi=True)
              if safe_end is None:
                red_end = orig_cont_end - 1
                stop_cookie_loop = True
              else:
                red_end = safe_end
          else:
            red_end = _scan_unclosed_cookie_container_end(
                text,
                max(p + 1, fail_stop_pos),
                esc_quote_mode=esc_quote_mode,
            )
            stopped_at_nl = False
            if red_end < n:
              if text[red_end] in ("\r", "\n"):
                stopped_at_nl = True
              elif (
                  esc_quote_mode
                  and text[red_end] == "\\"
                  and red_end + 1 < n
                  and text[red_end + 1] in ("n", "r")
              ):
                stopped_at_nl = (
                    _count_backslashes_ending_at(text, red_end) % 2 == 1
                )
            frag = text[p:red_end]
            if (
                can_recurse
                and stopped_at_nl
                and "=" not in frag
                and (
                    ":" not in frag
                    or (
                        len(frag) > 1
                        and _is_clean_colon_note(
                            frag[1:],
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                        )
                    )
                )
                and not _has_suspicious_cookie_diag_content(frag[1:])
                and not _has_unallowlisted_standalone_cookie_item(frag[1:])
                and _scrub_text_at_depth(
                    frag,
                    _depth=_depth + 1,
                    _cookie_depth=_cookie_depth + 1,
                )
                == frag
                and _CRITICAL_ERROR_MARKERS_RE.search(frag) is not None
                and any(c.isspace() for c in frag)
            ):
              break
            stop_cookie_loop = True
          if not preserved_mid_cont:
            if not cur_open or spans[-1][2] != "[REDACTED]":
              spans.append(
                  [
                      pos if (not spans and not saw_leading_diag) else p,
                      red_end,
                      "[REDACTED]",
                  ]
              )
              cur_open = True
            else:
              spans[-1][1] = red_end
            quoted_from_semi = False
            last_end = red_end
            p = red_end
            consumed_container = True
            if stop_cookie_loop:
              break
            skipped_diag = True
      elif (
          not found_pair
          and not has_name
          and p < n
          and text[p] in ("{", "[", "(")
      ):
        lead_res = _scan_cookie_leading_container(
            text,
            p,
            is_set_cookie=is_set_cookie,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            cache=quoted_cont_cache,
            ext_flag_cache=ext_flag_cache,
            cont_cache=cont_lead_cache,
            chain_cache=chain_cache,
            cont_end_fn=_find_bare_cont_end,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            non_prose_cache=non_prose_cache,
            scrubbed_cont_cache=scrubbed_cont_cache,
            diag_cont_cache=diag_cont_cache,
            allow_eol=saw_leading_diag,
            edq_memo=local_edq_memo,
            mid_seg_cache=mid_seg_cache,
            opaque_tok_cache=opaque_tok_cache,
            opaque_tok_end_cache=opaque_tok_end_cache,
        )
        if lead_res is None:
          break
        cont_end, cont_repl = lead_res
        is_redacted_lead = (
            cont_repl == "[REDACTED]"
            and _scan_cookie_diag_container_end(
                text,
                p,
                in_escaped_json=in_escaped_json,
                cont_end_fn=_find_bare_cont_end,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                diag_cont_cache=diag_cont_cache,
                edq_memo=local_edq_memo,
            )
            is None
        )
        saw_leading_diag = True
        redacted_lead_cont = is_redacted_lead
        if is_redacted_lead and is_set_cookie:
          found_pair = True
          cur_open = True
          spans.append([p, cont_end, cont_repl])
          last_end = cont_end
        else:
          cur_open = False
          if cont_repl is not None:
            if (
                cont_repl == "[REDACTED]"
                and spans
                and spans[-1][1] == p
                and spans[-1][2] == "[REDACTED]"
            ):
              spans[-1][1] = cont_end
            else:
              spans.append([p, cont_end, cont_repl])
            last_end = cont_end
        p = cont_end
        skipped_diag = True
        consumed_container = True
      elif not has_name:
        if (
            (found_pair or saw_leading_diag)
            and not has_eq
            and p < n
            and text[p] in (";", ",")
        ):
          adv_p, adv_semi, _ = _advance_cookie_sep(
              text,
              p,
              in_escaped_json=in_escaped_json,
              allow_comma=True,
              allow_bs=True,
          )
          adv_cand = _skip_cookie_benign_bs_runs(
              text, adv_p, in_escaped_json=in_escaped_json
          )
          has_adv_cand = adv_cand > adv_p and _has_cookie_next(
              adv_cand, from_semi=adv_semi
          )
          if has_adv_cand or _has_cookie_next(adv_p, from_semi=adv_semi):
            cur_open = bool(
                spans and spans[-1][1] == p and spans[-1][2] == "[REDACTED]"
            )
            p = adv_cand if has_adv_cand else adv_p
            quoted_from_semi = False
            prev_sep_was_semi = adv_semi
            prev_no_sep_eol = False
            prev_glued_quote = False
            skipped_diag = True
            continue
          else:
            break
        else:
          break
    if not has_eq and not skipped_diag:
      if found_pair or saw_leading_diag:
        is_sc_flag = (
            is_set_cookie
            and not (
                p < n
                and (
                    text[p] == ":"
                    or _COOKIE_KV_CONN_RE.match(text, p) is not None
                )
            )
            and _is_set_cookie_ext_flag(
                text,
                pair_name,
                p,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                cache=quoted_cont_cache,
                ext_flag_cache=ext_flag_cache,
                cont_cache=cont_lead_cache,
                allow_eol=found_pair,
                chain_cache=chain_cache,
                cont_end_fn=_find_bare_cont_end,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                non_prose_cache=non_prose_cache,
                scrubbed_cont_cache=scrubbed_cont_cache,
                diag_cont_cache=diag_cont_cache,
                edq_memo=local_edq_memo,
                mid_seg_cache=mid_seg_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
            )
        )
        if not is_sc_flag:
          diag_end = _scan_cookie_diag_non_eq_end(text, pair_name, p)
          if diag_end == p and p < n and text[p] in (" ", "\t"):
            mid_res = _scan_cookie_mid_segment(
                text,
                pair_start,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                from_semi=prev_sep_was_semi,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                mid_seg_cache=mid_seg_cache,
                edq_memo=local_edq_memo,
                opaque_tok_cache=opaque_tok_cache,
            )
            if (
                mid_res is not None
                and mid_res[0] == "DIAG"
                and mid_res[1] > diag_end
                and _cookie_chain_continues(
                    text,
                    pair_start,
                    "D",
                    node_end=mid_res[1],
                    is_set_cookie=is_set_cookie,
                    in_escaped_json=in_escaped_json,
                    has_unclosed_sq=has_unclosed_sq,
                    has_unclosed_dq=has_unclosed_dq,
                    from_semi=prev_sep_was_semi,
                    allow_eol_after_cont=found_pair,
                    chain_cache=chain_cache,
                    cont_end_fn=_find_bare_cont_end,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    non_prose_cache=non_prose_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                    diag_cont_cache=diag_cont_cache,
                    edq_memo=local_edq_memo,
                    mid_seg_cache=mid_seg_cache,
                    opaque_tok_cache=opaque_tok_cache,
                    opaque_tok_end_cache=opaque_tok_end_cache,
                )
            ):
              diag_end = mid_res[1]
          if (
              diag_end is None
              and pair_name.lower() in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
              and (
                  p >= n
                  or text[p] in (";", ",", " ", "\t", "\r", "\n")
                  or (in_escaped_json and text[p] == '"')
              )
          ):
            adv_e, adv_semi, adv_comma = _advance_cookie_sep(
                text,
                p,
                in_escaped_json=in_escaped_json,
                allow_comma=True,
                allow_bs=True,
            )
            adv_cand = _skip_cookie_benign_bs_runs(
                text, adv_e, in_escaped_json=in_escaped_json
            )
            if (adv_semi or adv_comma) and (
                _has_cookie_next(adv_e, from_semi=adv_semi)
                or (
                    adv_cand > adv_e
                    and _has_cookie_next(adv_cand, from_semi=adv_semi)
                )
            ):
              diag_end = p
          if diag_end is None:
            mid_res = _scan_cookie_mid_segment(
                text,
                pair_start,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                from_semi=prev_sep_was_semi,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                mid_seg_cache=mid_seg_cache,
                edq_memo=local_edq_memo,
                opaque_tok_cache=opaque_tok_cache,
            )
            if mid_res is None:
              break
            mid_kind, mid_end = mid_res
            chain_ok = _cookie_chain_continues(
                text,
                pair_start,
                "D" if mid_kind == "DIAG" else "B",
                node_end=mid_end,
                is_set_cookie=is_set_cookie,
                in_escaped_json=in_escaped_json,
                has_unclosed_sq=has_unclosed_sq,
                has_unclosed_dq=has_unclosed_dq,
                from_semi=prev_sep_was_semi,
                allow_eol_after_cont=found_pair,
                chain_cache=chain_cache,
                cont_end_fn=_find_bare_cont_end,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
                non_prose_cache=non_prose_cache,
                scrubbed_cont_cache=scrubbed_cont_cache,
                diag_cont_cache=diag_cont_cache,
                edq_memo=local_edq_memo,
                mid_seg_cache=mid_seg_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
            )
            if chain_ok:
              if mid_kind == "DIAG":
                cur_open = False
                quoted_from_semi = False
                p = mid_end
                skipped_diag = True
                consumed_diag = True
              else:
                quoted_from_semi = False
                p = mid_end
            elif (
                mid_kind == "REDACT"
                and ((found_pair and prev_sep_was_semi) or prev_no_sep_eol)
                and has_name
                and mid_end == p
                and _is_opaque_nameless_cookie_token(
                    pair_name, opaque_tok_cache=opaque_tok_cache
                )
            ):
              quoted_from_semi = False
              p = mid_end
            else:
              break
          else:
            cur_open = False
            quoted_from_semi = False
            p = diag_end
            skipped_diag = True
            consumed_diag = True
      elif attached_diag_end is not None:
        pass
      elif (
          diag_end := _scan_cookie_diag_non_eq_end(text, pair_name, p)
      ) is not None:
        saw_leading_diag = True
        cur_open = False
        p = diag_end
        skipped_diag = True
        consumed_diag = True
      elif (
          is_set_cookie
          and has_name
          and not (
              p < n
              and (
                  text[p] == ":"
                  or _COOKIE_KV_CONN_RE.match(text, p) is not None
              )
          )
          and _is_set_cookie_ext_flag(
              text,
              pair_name,
              p,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              cache=quoted_cont_cache,
              ext_flag_cache=ext_flag_cache,
              cont_cache=cont_lead_cache,
              allow_eol=False,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
      ):
        saw_leading_diag = True
      elif (
          has_name
          and not (
              p < n
              and text[p] != ":"
              and _COOKIE_KV_CONN_RE.match(text, p) is not None
          )
          and (
              mid_res := _scan_cookie_mid_segment(
                  text,
                  pair_start,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  mid_seg_cache=mid_seg_cache,
                  edq_memo=local_edq_memo,
                  opaque_tok_cache=opaque_tok_cache,
              )
          )
          is not None
          and mid_res[0] == "DIAG"
          and _cookie_chain_continues(
              text,
              pair_start,
              "D",
              node_end=mid_res[1],
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              from_semi=False,
              allow_eol_after_cont=False,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
      ):
        saw_leading_diag = True
        cur_open = False
        quoted_from_semi = False
        p = mid_res[1]
        skipped_diag = True
        consumed_diag = True
      elif (
          is_set_cookie
          and has_name
          and pair_name.lower() in _SET_COOKIE_BOOL_ATTRS
      ):
        break
      elif p < n and (
          text[p] == ":" or _COOKIE_KV_CONN_RE.match(text, p) is not None
      ):
        if is_sensitive_key(pair_name):
          return None
        if text[p] == ":" and p + 1 < n and not text[p + 1].isspace():
          p = _scan_bare_value_end(text, pair_start)
        stop_cookie_loop = True
    if has_eq and not has_name:
      rhs_after_eq = _skip_cookie_hws(
          text, p + 1, in_escaped_json=in_escaped_json
      )
      is_empty_bare_eq = (
          rhs_after_eq >= n
          or text[rhs_after_eq] in (";", ",", ")", "]", "}", "\r", "\n")
          or (in_escaped_json and text[rhs_after_eq] == '"')
          or _is_cookie_header_end(
              text, rhs_after_eq, in_escaped_json=in_escaped_json
          )
      )
      if is_empty_bare_eq:
        if _cookie_chain_continues(
            text,
            p,
            "B",
            node_end=p + 1,
            is_set_cookie=is_set_cookie,
            in_escaped_json=in_escaped_json,
            has_unclosed_sq=has_unclosed_sq,
            has_unclosed_dq=has_unclosed_dq,
            from_semi=prev_sep_was_semi,
            allow_eol_after_cont=found_pair,
            chain_cache=chain_cache,
            cont_end_fn=_find_bare_cont_end,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
            non_prose_cache=non_prose_cache,
            scrubbed_cont_cache=scrubbed_cont_cache,
            diag_cont_cache=diag_cont_cache,
            edq_memo=local_edq_memo,
            mid_seg_cache=mid_seg_cache,
            opaque_tok_cache=opaque_tok_cache,
            opaque_tok_end_cache=opaque_tok_end_cache,
        ):
          p += 1
          bare_eq_consumed = True
        else:
          break
    if has_eq:
      diag_kv_end = (
          _scan_cookie_diag_kv_end(
              text, pair_start, in_escaped_json=in_escaped_json
          )
          if found_pair
          else None
      )
      if diag_kv_end is None:
        phrase_end = _scan_cookie_diag_kv_phrase_end(
            text,
            pair_start,
            in_escaped_json=in_escaped_json,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
        )
        if phrase_end is not None and (
            found_pair
            or (
                pair_name.lower() == "samesite"
                and _cookie_chain_continues(
                    text,
                    pair_start,
                    "D",
                    node_end=phrase_end,
                    is_set_cookie=is_set_cookie,
                    in_escaped_json=in_escaped_json,
                    has_unclosed_sq=has_unclosed_sq,
                    has_unclosed_dq=has_unclosed_dq,
                    from_semi=prev_sep_was_semi,
                    allow_eol_after_cont=found_pair,
                    chain_cache=chain_cache,
                    cont_end_fn=_find_bare_cont_end,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    non_prose_cache=non_prose_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                    diag_cont_cache=diag_cont_cache,
                    edq_memo=local_edq_memo,
                    mid_seg_cache=mid_seg_cache,
                    opaque_tok_cache=opaque_tok_cache,
                    opaque_tok_end_cache=opaque_tok_end_cache,
                )
            )
        ):
          diag_kv_end = phrase_end
          if not found_pair:
            saw_leading_diag = True
      if diag_kv_end is not None:
        cur_open = False
        p = diag_kv_end
        skipped_diag = True
        consumed_diag = True
    glued_after_rhs_quote = False
    if has_eq and not skipped_diag and not bare_eq_consumed:
      seen_eq_pair = True
      quoted_from_semi = False
      p += 1
      rhs_p = _skip_cookie_hws(
          text, p, in_escaped_json=in_escaped_json, allow_eq_ls=True
      )
      if (
          rhs_p > p
          and ("\u2028" in text[p:rhs_p] or "\u2029" in text[p:rhs_p])
          and not had_ws_eq
      ):
        # Preserve Cookie: sid=\u2028+ERROR: ok boundary when ZL/ZP is not bridging key-eq.
        rhs_tok_end = _scan_cookie_bare_token(
            text, rhs_p, in_escaped_json=in_escaped_json
        )
        rhs_cand_tok = text[rhs_p:rhs_tok_end] if rhs_tok_end > rhs_p else ""
        if rhs_cand_tok and (
            _CRITICAL_ERROR_MARKERS_RE.fullmatch(rhs_cand_tok) is not None
            or _is_safe_leading_ws_eq_status_word(rhs_cand_tok)
            or (
                rhs_cand_tok.lower() in _COOKIE_PROSE_NOTE_LABELS
                and rhs_tok_end < n
                and text[rhs_tok_end] == ":"
            )
        ):
          rhs_p = p
      if (
          rhs_p > p
          and rhs_p < n
          and text[rhs_p] not in (";", ",", "\r", "\n", "\u2028", "\u2029")
          and not (in_escaped_json and text[rhs_p] == '"')
          and not _is_cookie_header_end(
              text, rhs_p, in_escaped_json=in_escaped_json
          )
      ):
        had_ws_eq = True
        p = rhs_p
      date_m = (
          _HTTP_COOKIE_DATE_RE.match(text, p)
          if pair_name.lower() == "expires"
          else None
      )
      if date_m is not None:
        p = date_m.end()
      else:
        lead_bs = 0
        while p + lead_bs < n and text[p + lead_bs] == "\\":
          lead_bs += 1
        if (
            lead_bs > 0
            and lead_bs % 2 == 1
            and p + lead_bs < n
            and text[p + lead_bs] in ('"', "'")
        ):
          val_start = p
          q = text[p + lead_bs]
          close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
          val_open_end = p + lead_bs + 1
          p = val_open_end
          stopped_at_outer_q = False
          while p < n:
            ch = text[p]
            if ch in ("\r", "\n"):
              break
            if ch == '"' or ch == q:
              stopped_at_outer_q = True
              break
            if ch == "\\":
              bs = 0
              while p + bs < n and text[p + bs] == "\\":
                bs += 1
              if p + bs < n and text[p + bs] == q:
                if ((bs + 1) & -(bs + 1)) < low_zero:
                  p += bs
                  stopped_at_outer_q = True
                  break
                if bs % period == close_mod:
                  if q == '"' and _quote_opens_kv_at(
                      text, p + bs - 1, escaped_dq=True
                  ):
                    stopped_at_outer_q = True
                    stop_cookie_loop = True
                    if not any(c.isalnum() for c in text[val_open_end:p]):
                      p = val_start
                    break
                  p += bs + 1
                  break
                p += bs + 1
                continue
              if p + bs < n and text[p + bs] == '"':
                if ((bs + 1) & -(bs + 1)) < low_zero:
                  p += bs
                  stopped_at_outer_q = True
                  break
                p += bs + 1
                continue
              if p + bs < n and text[p + bs] in ("r", "n") and bs % 2 == 1:
                p += bs - 1
                stopped_at_outer_q = True
                break
              p += bs
              continue
            p += 1
          if not stopped_at_outer_q:
            p, glued_after_rhs_quote = _consume_rhs_quote_suffix(p)
        elif (
            lead_bs > 0
            and lead_bs % 2 == 0
            and p + lead_bs < n
            and text[p + lead_bs] == "'"
            and p + lead_bs + 1 < n
            and text[p + lead_bs + 1] not in ",}]) \t\r\n"
        ):
          val_start = p
          val_open_end = p + lead_bs + 1
          scan = val_open_end
          close_end: int | None = None
          while scan < n:
            ch = text[scan]
            if ch in ("\r", "\n", '"'):
              break
            if ch == "'":
              if _quote_opens_kv_at(text, scan, escaped_dq=False):
                stop_cookie_loop = True
                close_end = (
                    val_start
                    if not any(c.isalnum() for c in text[val_open_end:scan])
                    else scan
                )
              else:
                close_end = scan + 1
              break
            if ch == "\\":
              bs = 0
              while scan + bs < n and text[scan + bs] == "\\":
                bs += 1
              if scan + bs < n and text[scan + bs] == "'":
                if in_escaped_json and bs % 2 == 1:
                  break
                is_close = (
                    (bs // 2) % 2 == 0 if in_escaped_json else bs % 2 == 0
                )
                if is_close:
                  q_pos = scan + bs
                  if _quote_opens_kv_at(text, q_pos, escaped_dq=False):
                    stop_cookie_loop = True
                    close_end = (
                        val_start
                        if not any(
                            c.isalnum() for c in text[val_open_end:q_pos]
                        )
                        else q_pos
                    )
                  else:
                    close_end = q_pos + 1
                  break
                scan += bs + 1
                continue
              if scan + bs < n and text[scan + bs] == '"':
                if bs % 2 == 0:
                  break
                scan += bs + 1
                continue
              if (
                  scan + bs < n
                  and text[scan + bs] in ("r", "n")
                  and bs % 2 == 1
              ):
                break
              scan += bs
              continue
            scan += 1
          if close_end is not None:
            p = close_end
          else:
            p += lead_bs + 1
            while (
                p < n and not text[p].isspace() and text[p] not in ';)}]\r\n"'
            ):
              if text[p] == "\\":
                bs = 0
                while p + bs < n and text[p + bs] == "\\":
                  bs += 1
                if (
                    p + bs < n
                    and text[p + bs] in ("t", "r", "n")
                    and bs % 2 == 1
                ):
                  p += bs - 1
                  break
                if p + bs < n and text[p + bs] == '"':
                  if bs % 2 == 1:
                    p += bs + 1
                    continue
                  p += bs
                  break
                p += bs
              else:
                p += 1
        elif p < n and text[p] in ('"', "'"):
          val_start = p
          end_q = _scan_same_line_quote_end(
              text, p, in_escaped_json=in_escaped_json
          )
          if end_q is not None:
            if _quote_opens_kv_at(text, end_q - 1, escaped_dq=False):
              stop_cookie_loop = True
              if any(c.isalnum() for c in text[val_start + 1 : end_q - 1]):
                p = end_q - 1
            else:
              p, glued_after_rhs_quote = _consume_rhs_quote_suffix(end_q)
          else:
            open_q = text[val_start]
            consumed_to_semi = False
            if p >= no_semi_until:
              probe = val_start + 1
              while probe < n:
                pch = text[probe]
                if pch in ";}\r\n]":
                  break
                if pch == ")" and has_unclosed_paren:
                  break
                if pch == '"' and open_q == "'":
                  break
                if pch == "'" and open_q == '"' and has_unclosed_sq:
                  break
                if pch in ('"', "'") and _quote_opens_kv_at(
                    text, probe, escaped_dq=False, allow_semicolon_key=True
                ):
                  while probe > val_start + 1 and text[probe - 1] in (
                      " ",
                      "\t",
                  ):
                    probe -= 1
                  if probe > val_start + 1 and text[probe - 1] == ",":
                    probe -= 1
                  break
                if pch == "\\":
                  bs = 0
                  while probe + bs < n and text[probe + bs] == "\\":
                    bs += 1
                  if (
                      probe + bs < n
                      and text[probe + bs] in ("t", "r", "n")
                      and bs % 2 == 1
                  ):
                    probe += bs - 1
                    break
                  probe += bs
                else:
                  probe += 1
              if probe < n and text[probe] == ";":
                p = probe
                consumed_to_semi = True
              else:
                no_semi_until = probe
            else:
              probe = no_semi_until
            if not consumed_to_semi:
              stop_cookie_loop = True
              p = _unterminated_quote_error_stop(
                  text, val_start + 1, probe, include_escaped_nl=True
              )
        else:
          local_paren = 0
          local_brack = 0
          local_brace = 0
          val_start = p
          just_passed_comma_sep = False
          mid_cont_disabled = False
          while p < n and not text[p].isspace() and text[p] not in (";", '"'):
            was_comma_sep = just_passed_comma_sep
            just_passed_comma_sep = False
            ch = text[p]
            in_lead_cont = ch in ("{", "[", "(") and (
                p == val_start
                or was_comma_sep
                or (
                    ch in ("{", "[")
                    and p > val_start
                    and p - val_start <= 4
                    and text[p - 1] == ":"
                    and text[val_start : p - 1].isalpha()
                )
            )
            if in_lead_cont:
              c_end = _paren_c_end_safe(
                  p, _find_bare_cont_end(p), require_semi=True
              )
              if c_end is not None and not (
                  was_comma_sep
                  and can_recurse
                  and (
                      _is_safe_cookie_crit_container(
                          text[p:c_end],
                          esc_quote_mode=in_escaped_json,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          cache_key=(p + 1, c_end - 1, in_escaped_json),
                          safe_crit_cache=safe_crit_cache,
                          scrubbed_cont_cache=scrubbed_cont_cache,
                      )
                      or _is_cookie_diag_container_prose(
                          text[p + 1 : c_end - 1],
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                      )
                      or (
                          ch in ("[", "{")
                          and not _is_cookie_non_prose_container(
                              text,
                              p,
                              c_end,
                              in_escaped_json=in_escaped_json,
                              _depth=_depth,
                              _cookie_depth=_cookie_depth,
                              non_prose_cache=non_prose_cache,
                              scrubbed_cont_cache=scrubbed_cont_cache,
                          )
                      )
                      or (
                          ch == "("
                          and _is_cookie_url_paren(
                              text[p + 1 : c_end - 1],
                              _depth=_depth,
                              _cookie_depth=_cookie_depth,
                          )
                      )
                  )
              ):
                p = c_end
                continue
              if c_end is not None:
                in_lead_cont = False
            if (
                ch in ("{", "[", "(")
                and not in_lead_cont
                and not mid_cont_disabled
            ):
              diag_res = _scan_cookie_diag_container_end(
                  text,
                  p,
                  in_escaped_json=in_escaped_json,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
              )
              if diag_res is not None and diag_res[1] is None:
                attached_diag_end = diag_res[0]
                break
              c_end = _paren_c_end_safe(
                  p, _find_bare_cont_end(p), require_semi=(p == val_start)
              )
              if c_end is None:
                mid_cont_disabled = True
              elif ch == "(":
                if can_recurse and _is_cookie_diag_container_prose(
                    text[p + 1 : c_end - 1],
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                ):
                  attached_diag_end = c_end
                  break
                p = c_end
                continue
              elif (
                  ch == "["
                  and can_recurse
                  and not _is_cookie_non_prose_container(
                      text,
                      p,
                      c_end,
                      in_escaped_json=in_escaped_json,
                      _depth=_depth,
                      _cookie_depth=_cookie_depth,
                      non_prose_cache=non_prose_cache,
                      scrubbed_cont_cache=scrubbed_cont_cache,
                  )
              ):
                if (
                    _scrub_text_at_depth(
                        text[p:c_end],
                        _depth=_depth + 1,
                        _cookie_depth=_cookie_depth + 1,
                    )
                    == text[p:c_end]
                ):
                  attached_diag_end = c_end
                  break
                p = c_end
                continue
              elif (
                  was_comma_sep
                  and can_recurse
                  and ch == "{"
                  and _CRITICAL_ERROR_MARKERS_RE.search(text[p:c_end])
                  is not None
                  and not _is_cookie_json_dict_or_list(
                      text[p:c_end], in_escaped_json=in_escaped_json
                  )
                  and (
                      _is_safe_cookie_crit_container(
                          text[p:c_end],
                          esc_quote_mode=in_escaped_json,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          cache_key=(p + 1, c_end - 1, in_escaped_json),
                          safe_crit_cache=safe_crit_cache,
                          scrubbed_cont_cache=scrubbed_cont_cache,
                      )
                      or not _is_cookie_non_prose_container(
                          text,
                          p,
                          c_end,
                          in_escaped_json=in_escaped_json,
                          _depth=_depth,
                          _cookie_depth=_cookie_depth,
                          non_prose_cache=non_prose_cache,
                          scrubbed_cont_cache=scrubbed_cont_cache,
                      )
                  )
                  and _scrub_text_at_depth(
                      text[p:c_end],
                      _depth=_depth + 1,
                      _cookie_depth=_cookie_depth + 1,
                  )
                  == text[p:c_end]
              ):
                attached_diag_end = c_end
                break
              else:
                p = c_end
                continue
            if ch == "[":
              local_brack += 1
              p += 1
              continue
            if ch == "]":
              if local_brack > 0:
                local_brack -= 1
                p += 1
                continue
              break
            if ch == "{":
              local_brace += 1
              p += 1
              continue
            if ch == "}":
              if local_brace > 0:
                local_brace -= 1
                p += 1
                continue
              break
            if ch == "(":
              local_paren += 1
              p += 1
              continue
            if ch == ")":
              if local_paren > 0:
                local_paren -= 1
                p += 1
                continue
              if (
                  p + 1 < n
                  and not text[p + 1].isspace()
                  and text[p + 1] not in ",;)}]\"'"
              ):
                p += 1
                continue
              if has_unclosed_paren:
                break
              p += 1
              continue
            if ch == "'":
              if (
                  p + 1 < n
                  and not text[p + 1].isspace()
                  and text[p + 1] not in ",;)}]\"'"
              ):
                p += 1
                continue
              if has_unclosed_sq:
                break
              p += 1
              continue
            if ch == ",":
              if p + 1 >= n or text[p + 1].isspace():
                break
              if in_escaped_json and text[p + 1 : p + 3] == '\\"':
                if (
                    not has_unclosed_dq
                    and _scan_closed_cookie_edq_end(p + 1, 1) is None
                    and _is_compact_unclosed_comma_semi(
                        text,
                        p + 3,
                        in_escaped_json=True,
                        has_unclosed_paren=has_unclosed_paren,
                        has_unclosed_sq=has_unclosed_sq,
                        has_unclosed_dq=has_unclosed_dq,
                        is_set_cookie=is_set_cookie,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                        cont_end_fn=_find_bare_cont_end,
                    )
                ):
                  p += 3
                  continue
                break
              if text[p + 1] in ("{", "[", "("):
                _c_end = _find_bare_cont_end(p + 1)
                if _c_end is not None and (
                    _scan_cookie_diag_container_end(
                        text,
                        p + 1,
                        in_escaped_json=in_escaped_json,
                        cont_end_fn=_find_bare_cont_end,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                        diag_cont_cache=diag_cont_cache,
                        edq_memo=local_edq_memo,
                    )
                    is not None
                    or _scan_cookie_leading_container(
                        text,
                        p + 1,
                        is_set_cookie=is_set_cookie,
                        in_escaped_json=in_escaped_json,
                        has_unclosed_sq=has_unclosed_sq,
                        has_unclosed_dq=has_unclosed_dq,
                        cache=quoted_cont_cache,
                        ext_flag_cache=ext_flag_cache,
                        cont_cache=cont_lead_cache,
                        allow_eol=found_pair,
                        chain_cache=chain_cache,
                        cont_end_fn=_find_bare_cont_end,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                        non_prose_cache=non_prose_cache,
                        scrubbed_cont_cache=scrubbed_cont_cache,
                        diag_cont_cache=diag_cont_cache,
                        edq_memo=local_edq_memo,
                        mid_seg_cache=mid_seg_cache,
                    )
                    is not None
                    or (
                        can_recurse
                        and (
                            _is_safe_cookie_crit_container(
                                text[p + 1 : _c_end],
                                esc_quote_mode=in_escaped_json,
                                _depth=_depth,
                                _cookie_depth=_cookie_depth,
                                cache_key=(p + 2, _c_end - 1, in_escaped_json),
                                safe_crit_cache=safe_crit_cache,
                                scrubbed_cont_cache=scrubbed_cont_cache,
                            )
                            or _is_cookie_diag_container_prose(
                                text[p + 2 : _c_end - 1],
                                _depth=_depth,
                                _cookie_depth=_cookie_depth,
                            )
                            or (
                                text[p + 1] in ("[", "{")
                                and not _is_cookie_non_prose_container(
                                    text,
                                    p + 1,
                                    _c_end,
                                    in_escaped_json=in_escaped_json,
                                    _depth=_depth,
                                    _cookie_depth=_cookie_depth,
                                    non_prose_cache=non_prose_cache,
                                    scrubbed_cont_cache=scrubbed_cont_cache,
                                )
                            )
                            or (
                                text[p + 1] == "("
                                and _is_cookie_url_paren(
                                    text[p + 2 : _c_end - 1],
                                    _depth=_depth,
                                    _cookie_depth=_cookie_depth,
                                )
                            )
                        )
                    )
                ):
                  break
              if text[p + 1] == "\\":
                after_comma_bs = _skip_cookie_benign_bs_runs(
                    text, p + 1, in_escaped_json=in_escaped_json
                )
                if after_comma_bs > p + 1:
                  if (
                      after_comma_bs >= n
                      or any(c != "\\" for c in text[p + 1 : after_comma_bs])
                      or text[after_comma_bs] in (",", ";", ")", "]", "}")
                      or _is_cookie_header_end(
                          text, after_comma_bs, in_escaped_json=in_escaped_json
                      )
                      or _starts_cookie_eq_pair(text, after_comma_bs)
                      or _starts_cookie_diag_non_eq_at(
                          text, after_comma_bs, in_escaped_json=in_escaped_json
                      )
                  ):
                    break
                  if text[after_comma_bs] in ("{", "[", "("):
                    if (
                        _scan_cookie_diag_container_end(
                            text,
                            after_comma_bs,
                            in_escaped_json=in_escaped_json,
                            cont_end_fn=_find_bare_cont_end,
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                            diag_cont_cache=diag_cont_cache,
                            edq_memo=local_edq_memo,
                        )
                        is not None
                        or _scan_cookie_leading_container(
                            text,
                            after_comma_bs,
                            is_set_cookie=is_set_cookie,
                            in_escaped_json=in_escaped_json,
                            has_unclosed_sq=has_unclosed_sq,
                            has_unclosed_dq=has_unclosed_dq,
                            cache=quoted_cont_cache,
                            ext_flag_cache=ext_flag_cache,
                            cont_cache=cont_lead_cache,
                            allow_eol=found_pair,
                            chain_cache=chain_cache,
                            cont_end_fn=_find_bare_cont_end,
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                            non_prose_cache=non_prose_cache,
                            scrubbed_cont_cache=scrubbed_cont_cache,
                            diag_cont_cache=diag_cont_cache,
                            edq_memo=local_edq_memo,
                            mid_seg_cache=mid_seg_cache,
                        )
                        is not None
                    ):
                      break
                    c_end = _find_bare_cont_end(after_comma_bs)
                    if c_end is not None:
                      c_inner = text[after_comma_bs + 1 : c_end - 1]
                      if (
                          any(c.isspace() for c in c_inner)
                          and "=" not in c_inner
                          and ":" not in c_inner
                      ):
                        c_sep, c_semi, c_comma = _advance_cookie_sep(
                            text,
                            c_end,
                            in_escaped_json=in_escaped_json,
                            allow_comma=True,
                            allow_bs=True,
                        )
                        if not c_comma and (
                            c_semi
                            or _is_cookie_header_end(
                                text,
                                c_sep,
                                in_escaped_json=in_escaped_json,
                            )
                        ):
                          break
                  elif text[after_comma_bs] in ('"', "'"):
                    if (
                        _scan_same_line_quote_end(
                            text,
                            after_comma_bs,
                            in_escaped_json=in_escaped_json,
                        )
                        is not None
                    ):
                      break
                  else:
                    lbs = _odd_escaped_dq_lead_bs(text, after_comma_bs)
                    if (
                        lbs > 0
                        and _scan_closed_cookie_edq_end(after_comma_bs, lbs)
                        is not None
                    ):
                      break
                if _skip_cookie_hws(
                    text, p + 1, in_escaped_json=in_escaped_json
                ) > p + 1 or _is_cookie_header_end(
                    text, p + 1, in_escaped_json=in_escaped_json
                ):
                  break
              peek = p + 1
              has_kv_sep = False
              while (
                  peek < n
                  and not text[peek].isspace()
                  and text[peek] not in ",;)}]\"'{[("
              ):
                if text[peek] in (":", "="):
                  has_kv_sep = True
                  break
                if text[peek] == "\\":
                  bs = 0
                  while peek + bs < n and text[peek + bs] == "\\":
                    bs += 1
                  if (
                      peek + bs < n
                      and text[peek + bs] in ("t", "r", "n")
                      and bs % 2 == 1
                  ):
                    break
                  peek += bs
                else:
                  peek += 1
              if has_kv_sep or (
                  peek == p + 1 and text[p + 1] not in (",", "{", "[", "(")
              ):
                if not has_kv_sep and (
                    (
                        text[p + 1] == '"'
                        and not in_escaped_json
                        and not has_unclosed_dq
                        and _scan_closed_cookie_quote_end(p + 1) is None
                        and _is_compact_unclosed_comma_semi(
                            text,
                            p + 2,
                            in_escaped_json=False,
                            has_unclosed_paren=has_unclosed_paren,
                            has_unclosed_sq=has_unclosed_sq,
                            has_unclosed_dq=has_unclosed_dq,
                            is_set_cookie=is_set_cookie,
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                            cont_end_fn=_find_bare_cont_end,
                        )
                    )
                    or (
                        text[p + 1] == "'"
                        and not has_unclosed_sq
                        and _scan_closed_cookie_quote_end(p + 1) is None
                        and _is_compact_unclosed_comma_semi(
                            text,
                            p + 2,
                            in_escaped_json=in_escaped_json,
                            has_unclosed_paren=has_unclosed_paren,
                            has_unclosed_sq=has_unclosed_sq,
                            has_unclosed_dq=has_unclosed_dq,
                            is_set_cookie=is_set_cookie,
                            _depth=_depth,
                            _cookie_depth=_cookie_depth,
                            cont_end_fn=_find_bare_cont_end,
                        )
                    )
                ):
                  p += 2
                  continue
                break
              just_passed_comma_sep = True
              p += 1
              continue
            if ch == "\\":
              bs = 0
              while p + bs < n and text[p + bs] == "\\":
                bs += 1
              if p + bs < n and text[p + bs] in ("t", "r", "n") and bs % 2 == 1:
                p += bs - 1
                break
              if p + bs < n and text[p + bs] in ('"', "'"):
                if in_escaped_json and text[p + bs] == '"' and bs == 1:
                  break
                if bs % 2 == 1:
                  p += bs + 1
                  continue
                p += bs
                break
              just_passed_comma_sep = was_comma_sep
              p += bs
              continue
            p += 1
          if (
              had_ws_eq
              and attached_diag_end is None
              and not stop_cookie_loop
              and p > val_start
              and text[p - 1] not in ".!?"
          ):
            rhs_first_tok = text[val_start:p]
            rhs_prev_low = rhs_first_tok.lower()
            saw_rhs_sensitive = (
                rhs_prev_low in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
                or rhs_prev_low in _COOKIE_DIAG_SENSITIVE_STEMS
            )
            saw_rhs_opaque = _is_opaque_nameless_cookie_token(
                rhs_first_tok, opaque_tok_cache=opaque_tok_cache
            )
            ws_redact_until = -1
            while p < n and text[p] in (" ", "\t"):
              nxt_ws_p = _skip_cookie_hws(
                  text, p, in_escaped_json=in_escaped_json
              )
              if (
                  nxt_ws_p <= p
                  or nxt_ws_p >= n
                  or _is_nested_cookie_hdr_at(text, nxt_ws_p)
                  or _starts_cookie_ws_eq_pair(
                      text, nxt_ws_p, in_escaped_json=in_escaped_json
                  )
              ):
                break
              if (
                  text[nxt_ws_p] in ('"', "'")
                  or _odd_escaped_dq_lead_bs(text, nxt_ws_p) > 0
              ):
                q_ws_end = _scan_cookie_quoted_token_end(
                    text,
                    nxt_ws_p,
                    in_escaped_json=in_escaped_json,
                    has_unclosed_sq=has_unclosed_sq,
                    has_unclosed_dq=has_unclosed_dq,
                )
                if q_ws_end is not None and not _is_quoted_cookie_diag_token(
                    text,
                    nxt_ws_p,
                    q_ws_end,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                ):
                  p = q_ws_end
                  saw_rhs_opaque = True
                  ws_redact_until = -1
                  continue
                break
              nxt_ws_end = _scan_cookie_bare_token(
                  text, nxt_ws_p, in_escaped_json=in_escaped_json
              )
              if nxt_ws_end <= nxt_ws_p or (
                  nxt_ws_end < n
                  and (
                      text[nxt_ws_end] in ("=", ":")
                      or _COOKIE_KV_CONN_RE.match(text, nxt_ws_end) is not None
                  )
              ):
                break
              nxt_ws_tok = text[nxt_ws_p:nxt_ws_end]
              low_ws = nxt_ws_tok.lower()
              ws_at_seg_end = (
                  nxt_ws_end >= n
                  or text[nxt_ws_end] in (";", ",", ")", "]", "}")
                  or _is_cookie_header_end(
                      text,
                      _skip_cookie_hws(
                          text, nxt_ws_end, in_escaped_json=in_escaped_json
                      ),
                      in_escaped_json=in_escaped_json,
                  )
              )
              allow_sens_tail = (
                  low_ws == "value"
                  and (
                      rhs_prev_low in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
                      or rhs_prev_low in _COOKIE_DIAG_SENSITIVE_STEMS
                      or saw_rhs_sensitive
                  )
                  and ws_at_seg_end
              ) or (
                  low_ws == "reset"
                  and (saw_rhs_opaque or saw_rhs_sensitive)
                  and ws_at_seg_end
              )
              is_tok_opaque = _is_opaque_nameless_cookie_token(
                  nxt_ws_tok, opaque_tok_cache=opaque_tok_cache
              )
              if not allow_sens_tail:
                is_ws_prose = (
                    nxt_ws_tok[0] == "/"
                    or not any(c.isalnum() for c in nxt_ws_tok)
                    or low_ws in _COOKIE_DIAG_PROSE_STOPWORDS
                    or low_ws in _COOKIE_WS_EQ_PROSE_CONNECTORS
                    or low_ws in _COOKIE_DIAG_SAFE_WORDS
                    or low_ws in _COOKIE_DIAG_LOWER_FAILURE_STATUSES
                    or low_ws in _SAFE_AUTH_STATUS_VALUES
                    or _is_safe_cookie_diag_word(nxt_ws_tok)
                )
                if is_ws_prose:
                  if (
                      low_ws not in _COOKIE_WS_EQ_PROSE_CONNECTORS
                      and low_ws not in _COOKIE_DIAG_PROSE_STOPWORDS
                  ):
                    break
                  if nxt_ws_p >= ws_redact_until:
                    ws_mid = _scan_cookie_mid_segment(
                        text,
                        nxt_ws_p,
                        in_escaped_json=in_escaped_json,
                        has_unclosed_sq=has_unclosed_sq,
                        has_unclosed_dq=has_unclosed_dq,
                        from_semi=True,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                        mid_seg_cache=mid_seg_cache,
                        edq_memo=local_edq_memo,
                        opaque_tok_cache=opaque_tok_cache,
                    )
                    if ws_mid is None or ws_mid[0] != "REDACT":
                      break
                    ws_redact_until = ws_mid[1]
                elif not is_tok_opaque and not (
                    2 <= len(nxt_ws_tok) <= 19
                    and nxt_ws_tok.isascii()
                    and nxt_ws_tok.isalpha()
                    and nxt_ws_tok.islower()
                ):
                  break
                if not is_ws_prose and (
                    is_tok_opaque
                    or is_sensitive_key(nxt_ws_tok, is_container=False)
                ):
                  ws_redact_until = -1
              else:
                ws_redact_until = -1
              rhs_prev_low = low_ws
              if (
                  low_ws in _COOKIE_DIAG_SENSITIVE_LEAD_WORDS
                  or low_ws in _COOKIE_DIAG_SENSITIVE_STEMS
              ):
                saw_rhs_sensitive = True
              if is_tok_opaque:
                saw_rhs_opaque = True
              p = nxt_ws_end
              if text[p - 1] in ".!?":
                break
    if not skipped_diag:
      found_pair = True
      if not cur_open or spans[-1][2] != "[REDACTED]":
        span_start = pos if (not spans and not saw_leading_diag) else pair_start
        spans.append([span_start, p, "[REDACTED]"])
        cur_open = True
      else:
        spans[-1][1] = p
      last_end = p
      if attached_diag_end is not None:
        cur_open = False
        p = attached_diag_end
      if stop_cookie_loop:
        break
    sep_end, saw_semi, saw_comma = _advance_cookie_sep(
        text,
        p,
        in_escaped_json=in_escaped_json,
        allow_comma=(
            seen_eq_pair
            or saw_leading_diag
            or saw_quoted_pair
            or attached_diag_end is not None
        ),
        allow_bs=True,
    )
    prev_sep_was_semi = saw_semi
    prev_no_sep_eol = False
    prev_glued_quote = False
    if saw_semi:
      quoted_from_semi = False
    if saw_semi or saw_comma:
      cand = _skip_cookie_benign_bs_runs(
          text, sep_end, in_escaped_json=in_escaped_json
      )
      if cand > sep_end and _has_cookie_next(cand, from_semi=saw_semi):
        p = cand
      elif (
          saw_semi
          and sep_end < n
          and not _is_cookie_header_end(
              text, sep_end, in_escaped_json=in_escaped_json
          )
          and not _is_nested_cookie_hdr_at(text, sep_end)
      ):
        p = sep_end
      elif _has_cookie_next(sep_end, from_semi=saw_semi):
        p = sep_end
      else:
        break
    elif (
        consumed_container
        or consumed_diag
        or consumed_quoted
        or glued_after_rhs_quote
        or attached_diag_end is not None
        or (
            has_eq
            and found_pair
            and not skipped_diag
            and p < n
            and text[p] in ("{", "[", "(")
        )
    ):
      cand = _skip_cookie_benign_bs_runs(
          text, sep_end, in_escaped_json=in_escaped_json
      )
      no_sep_cands = (sep_end, cand) if cand > sep_end else (sep_end,)
      adj_pos = (
          sep_end
          if sep_end < n and text[sep_end] in ("{", "[", "(")
          else (cand if cand < n and text[cand] in ("{", "[", "(") else -1)
      )
      if adj_pos >= 0 and _has_cookie_next(adj_pos, from_semi=False):
        p = adj_pos
      else:
        allow_ns_eol = found_pair or saw_leading_diag or redacted_lead_cont
        matched_ns: int | None = None
        matched_ns_opaque = False
        ns_q_eol = False
        matched_ns_q_eol = False
        for ns_idx in no_sep_cands:
          if _is_nested_cookie_hdr_at(text, ns_idx):
            continue
          ns_opaque_end = _scan_no_sep_opaque_cookie_tok_end(
              text,
              ns_idx,
              in_escaped_json=in_escaped_json,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          ns_match = ns_opaque_end is not None and _cookie_chain_continues(
              text,
              ns_idx,
              "B",
              node_end=ns_opaque_end,
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=has_unclosed_sq,
              has_unclosed_dq=has_unclosed_dq,
              from_semi=allow_ns_eol,
              allow_eol_after_cont=allow_ns_eol,
              chain_cache=chain_cache,
              cont_end_fn=_find_bare_cont_end,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=non_prose_cache,
              scrubbed_cont_cache=scrubbed_cont_cache,
              diag_cont_cache=diag_cont_cache,
              edq_memo=local_edq_memo,
              mid_seg_cache=mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          if (
              not ns_match
              and ns_opaque_end is None
              and ns_idx == p
              and consumed_quoted
          ):
            bare_k = _scan_cookie_bare_token(
                text, ns_idx, in_escaped_json=in_escaped_json
            )
            if (
                bare_k > ns_idx
                and any(c.isalnum() for c in text[ns_idx:bare_k])
                and not (bare_k < n and text[bare_k] in ("=", ":"))
                and _COOKIE_KV_CONN_RE.match(text, bare_k) is None
                and _cookie_chain_continues(
                    text,
                    ns_idx,
                    "B",
                    node_end=bare_k,
                    is_set_cookie=is_set_cookie,
                    in_escaped_json=in_escaped_json,
                    has_unclosed_sq=has_unclosed_sq,
                    has_unclosed_dq=has_unclosed_dq,
                    from_semi=allow_ns_eol,
                    allow_eol_after_cont=allow_ns_eol,
                    chain_cache=chain_cache,
                    cont_end_fn=_find_bare_cont_end,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                    non_prose_cache=non_prose_cache,
                    scrubbed_cont_cache=scrubbed_cont_cache,
                    diag_cont_cache=diag_cont_cache,
                    edq_memo=local_edq_memo,
                    mid_seg_cache=mid_seg_cache,
                    opaque_tok_cache=opaque_tok_cache,
                    opaque_tok_end_cache=opaque_tok_end_cache,
                )
            ):
              ns_match = True
          if not ns_match and ns_opaque_end is None:
            if (
                _starts_cookie_ws_eq_pair(
                    text, ns_idx, in_escaped_json=in_escaped_json
                )
                and (
                    ns_idx == p
                    or _scan_cookie_diag_kv_phrase_end(
                        text,
                        ns_idx,
                        in_escaped_json=in_escaped_json,
                        _depth=_depth,
                        _cookie_depth=_cookie_depth,
                    )
                    is None
                )
            ) or _starts_nonempty_nameless_cookie_eq(
                text, ns_idx, in_escaped_json=in_escaped_json
            ):
              ns_match = True
            elif (
                found_pair
                or redacted_lead_cont
                or (
                    ns_idx < n
                    and (
                        text[ns_idx] in ('"', "'")
                        or _odd_escaped_dq_lead_bs(text, ns_idx) > 0
                    )
                )
            ):
              ns_q_end = _scan_cookie_quoted_token_end(
                  text,
                  ns_idx,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
              )
              is_q_diag = ns_q_end is not None and _is_quoted_cookie_diag_token(
                  text,
                  ns_idx,
                  ns_q_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
              )
              q_eol = (
                  (found_pair or redacted_lead_cont)
                  if is_q_diag
                  else allow_ns_eol
              )
              ns_match = _cookie_chain_continues(
                  text,
                  ns_idx,
                  "Q",
                  is_set_cookie=is_set_cookie,
                  in_escaped_json=in_escaped_json,
                  has_unclosed_sq=has_unclosed_sq,
                  has_unclosed_dq=has_unclosed_dq,
                  from_semi=False,
                  allow_eol_after_cont=q_eol,
                  chain_cache=chain_cache,
                  cont_end_fn=_find_bare_cont_end,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
                  non_prose_cache=non_prose_cache,
                  scrubbed_cont_cache=scrubbed_cont_cache,
                  diag_cont_cache=diag_cont_cache,
                  edq_memo=local_edq_memo,
                  mid_seg_cache=mid_seg_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
              )
              if ns_match and q_eol and not is_q_diag:
                ns_q_eol = True
          if ns_match:
            matched_ns = ns_idx
            matched_ns_opaque = ns_opaque_end is not None
            matched_ns_q_eol = ns_q_eol
            if (
                not matched_ns_opaque
                and ns_idx == p
                and consumed_quoted
                and not _starts_cookie_ws_eq_pair(
                    text, ns_idx, in_escaped_json=in_escaped_json
                )
                and not _starts_nonempty_nameless_cookie_eq(
                    text, ns_idx, in_escaped_json=in_escaped_json
                )
                and not (
                    ns_idx < n
                    and (
                        text[ns_idx] in ('"', "'")
                        or _odd_escaped_dq_lead_bs(text, ns_idx) > 0
                    )
                )
            ):
              bare_k2 = _scan_cookie_bare_token(
                  text, ns_idx, in_escaped_json=in_escaped_json
              )
              if (
                  bare_k2 > ns_idx
                  and any(c.isalnum() for c in text[ns_idx:bare_k2])
                  and cur_open
                  and spans[-1][2] == "[REDACTED]"
              ):
                spans[-1][1] = bare_k2
                last_end = bare_k2
                matched_ns = bare_k2
            break
        prev_p = p
        if matched_ns is not None:
          p = matched_ns
          prev_no_sep_eol = allow_ns_eol and (
              matched_ns_opaque or matched_ns_q_eol
          )
          prev_glued_quote = (
              (
                  glued_after_rhs_quote
                  or ((consumed_quoted or consumed_diag) and sep_end == prev_p)
              )
              and p < n
              and (
                  text[p] in ('"', "'") or _odd_escaped_dq_lead_bs(text, p) > 0
              )
          )
        elif (
            (
                glued_after_rhs_quote
                or ((consumed_quoted or consumed_diag) and sep_end == p)
            )
            and p < n
            and (text[p] in ('"', "'") or _odd_escaped_dq_lead_bs(text, p) > 0)
        ):
          prev_glued_quote = True
        else:
          break
    else:
      break
  if not spans or last_end <= pos:
    return None
  prefix = text[pos : spans[0][0]] if spans[0][0] > pos else ""
  if len(spans) == 1:
    return (last_end, prefix + str(spans[0][2]))
  parts = [prefix, str(spans[0][2])]
  for k in range(1, len(spans)):
    parts.append(text[spans[k - 1][1] : spans[k][0]])
    parts.append(str(spans[k][2]))
  return (last_end, "".join(parts))


def _looks_like_json_object_open(
    text: str,
    pos: int,
    *,
    is_escaped: bool,
    nl_bs: int = 1,
) -> bool:
  """Returns True when ``{`` at ``pos`` opens a JSON object."""
  n = len(text)
  k = pos + 1
  while k < n:
    ch = text[k]
    if ch in (" ", "\t", "\r", "\n"):
      k += 1
      continue
    if is_escaped and ch == "\\":
      bs = 0
      while k + bs < n and text[k + bs] == "\\":
        bs += 1
      if (
          (bs == 1 or bs == nl_bs)
          and k + bs < n
          and text[k + bs] in ("t", "r", "n")
      ):
        k += bs + 1
        continue
    break
  if k >= n:
    return False
  if text[k] == "}":
    return True
  if is_escaped:
    if text[k] == "\\":
      bs = 0
      while k + bs < n and text[k + bs] == "\\":
        bs += 1
      if bs % 2 == 1 and k + bs < n and text[k + bs] == '"':
        return _quote_opens_kv_at(
            text, k + bs - 1, escaped_dq=True, allow_semicolon_key=True
        )
    if text[k] in ('"', "'"):
      return _quote_opens_kv_at(
          text, k, escaped_dq=False, allow_semicolon_key=True
      )
    return False
  return text[k] in ('"', "'") and _quote_opens_kv_at(
      text, k, escaped_dq=False, allow_semicolon_key=True
  )


def _resolve_json_object_close_pos(
    text: str,
    brace_pos: int,
    *,
    is_escaped: bool,
    low_zero: int,
    nl_bs: int,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
) -> int | None:
  """Returns the closing brace index for a JSON object starting at brace_pos."""
  close_pos: int | None = None
  if brace_index_cache is not None:
    cache_key = (is_escaped, low_zero)
    cached = brace_index_cache.get(cache_key)
    if cached is None:
      cached = _build_json_brace_index(
          text, is_escaped=is_escaped, low_zero=low_zero
      )
      brace_index_cache[cache_key] = cached
    close_pos = cached[1].get(brace_pos)
  if close_pos is None and _looks_like_json_object_open(
      text, brace_pos, is_escaped=is_escaped, nl_bs=nl_bs
  ):
    return _find_balanced_json_object_close_at(
        text,
        brace_pos,
        is_escaped=is_escaped,
        low_zero=low_zero,
        nl_bs=nl_bs,
    )
  return close_pos


def _is_balanced_outer_prose_after_brace(
    text: str,
    pos: int,
    *,
    quote_char: str,
    is_escaped: bool,
    lead_bs: int = 0,
    nl_bs: int = 1,
    prose_memo: dict[tuple[bool, int, str], dict[int, bool]] | None = None,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
) -> bool:
  """Returns True when prose after ``}``/``]`` has no lone closing quote."""
  n = len(text)
  close_mod = period = low_zero = 0
  if is_escaped:
    if lead_bs <= 0:
      return False
    close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)

  def _memo_key(idx: int, saw_esc: bool) -> int:
    return (idx << 1) | int(saw_esc)

  memo: dict[int, bool] | None = None
  start_key = _memo_key(pos, False)
  if prose_memo is not None:
    mkey = (is_escaped, low_zero, quote_char)
    memo = prose_memo.setdefault(mkey, {})
    if start_key in memo:
      return memo[start_key]
  checkpoints: list[int] = []
  active_brace_cache = (
      brace_index_cache if brace_index_cache is not None else {}
  )

  def _finish(ans: bool) -> bool:
    if memo is not None:
      memo[start_key] = ans
      for cp_key in checkpoints:
        memo[cp_key] = ans
    return ans

  in_quote = False
  saw_outer_escaped_q = False
  p = pos
  while p < n:
    ch = text[p]
    if ch in ("\r", "\n"):
      in_quote = False
      saw_outer_escaped_q = False
      p += 1
      continue
    if not in_quote:
      if ch in ("}", "]"):
        if memo is not None:
          ck = _memo_key(p + 1, saw_outer_escaped_q)
          if ck in memo:
            return _finish(memo[ck])
          checkpoints.append(ck)
      elif ch == "{" and _is_plausible_json_container_start(
          text, p, is_escaped=is_escaped, nl_bs=nl_bs
      ):
        m_close = _resolve_json_object_close_pos(
            text,
            p,
            is_escaped=is_escaped,
            low_zero=low_zero,
            nl_bs=nl_bs,
            brace_index_cache=active_brace_cache,
        )
        if m_close is not None:
          cp = m_close + 1
          if memo is not None:
            ck = _memo_key(cp, saw_outer_escaped_q)
            if ck in memo:
              return _finish(memo[ck])
            checkpoints.append(ck)
          p = cp
          continue
        if _looks_like_json_object_open(
            text, p, is_escaped=is_escaped, nl_bs=nl_bs
        ):
          return _finish(True)
    if not is_escaped:
      if ch == "\\":
        bs = 0
        while p + bs < n and text[p + bs] == "\\":
          bs += 1
        if p + bs < n and text[p + bs] == quote_char:
          if bs % 2 == 1:
            if not in_quote:
              saw_outer_escaped_q = True
            p += bs + 1
          else:
            p += bs
          continue
        if p + bs < n and text[p + bs] in ("\r", "\n"):
          in_quote = False
          saw_outer_escaped_q = False
          p += bs + 1
          continue
        p += bs if bs % 2 == 0 else min(n - p, bs + 1)
        continue
      if ch == quote_char:
        if (not in_quote or saw_outer_escaped_q) and _is_valid_json_member_end(
            text,
            p + 1,
            is_escaped=False,
            nl_bs=nl_bs,
            brace_index_cache=active_brace_cache,
        ):
          return _finish(False)
        if not in_quote and _quote_opens_kv_at(
            text, p, escaped_dq=False, allow_semicolon_key=True
        ):
          saw_outer_escaped_q = False
        in_quote = not in_quote
      p += 1
      continue
    if ch == '"' and quote_char == '"':
      return _finish(True)
    if ch == "\\":
      bs = 0
      while p + bs < n and text[p + bs] == "\\":
        bs += 1
      if p + bs < n and text[p + bs] == quote_char:
        if bs % period == close_mod:
          after_q = p + bs + 1
          if (
              not in_quote or saw_outer_escaped_q
          ) and _is_valid_json_member_end(
              text,
              after_q,
              is_escaped=True,
              nl_bs=nl_bs,
              lead_bs=lead_bs,
              brace_index_cache=active_brace_cache,
          ):
            return _finish(False)
          if not in_quote and _quote_opens_kv_at(
              text, p + bs - 1, escaped_dq=True, allow_semicolon_key=True
          ):
            saw_outer_escaped_q = False
          in_quote = not in_quote
        elif ((bs + 1) & -(bs + 1)) < low_zero:
          return _finish(True)
        elif not in_quote:
          saw_outer_escaped_q = True
        p += bs + 1
        continue
      if (bs == 1 or bs == nl_bs) and p + bs < n and text[p + bs] in ("n", "r"):
        in_quote = False
        saw_outer_escaped_q = False
        p += bs + 1
        continue
      p += max(1, bs)
      continue
    p += 1
  return _finish(True)


def _is_valid_json_member_end(
    text: str,
    pos: int,
    *,
    is_escaped: bool,
    nl_bs: int = 1,
    allow_prose_after_brace: bool = False,
    quote_char: str = '"',
    lead_bs: int = 0,
    prose_memo: dict[tuple[bool, int, str], dict[int, bool]] | None = None,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
) -> bool:
  """Returns True when ``pos`` terminates a JSON string member value."""
  n = len(text)
  q = pos
  saw_raw_nl = False
  while q < n:
    ch = text[q]
    if ch in (" ", "\t", "\r", "\n"):
      if ch in ("\r", "\n"):
        saw_raw_nl = True
      q += 1
      continue
    if is_escaped and ch == "\\":
      bs = 0
      while q + bs < n and text[q + bs] == "\\":
        bs += 1
      if (bs == 1 or bs == nl_bs) and q + bs < n and text[q + bs] in ("n", "r"):
        q += bs + 1
        continue
    break
  if q >= n:
    return True
  ch = text[q]
  if ch in ("}", "]"):
    if _is_outer_json_after_brace(
        text,
        q + 1,
        is_escaped=is_escaped,
        allow_sensitive_header=True,
        allow_open_brace=not allow_prose_after_brace,
        nl_bs=nl_bs,
    ):
      return True
    if allow_prose_after_brace:
      return _is_balanced_outer_prose_after_brace(
          text,
          q + 1,
          quote_char=quote_char,
          is_escaped=is_escaped,
          lead_bs=lead_bs,
          nl_bs=nl_bs,
          prose_memo=prose_memo,
          brace_index_cache=brace_index_cache,
      )
    return False
  if ch == ",":
    return _is_json_comma_member_sep(
        text, q, is_escaped_dq=is_escaped, nl_bs=nl_bs
    )
  if ch == "{" and saw_raw_nl:
    matched_obj = False
    obj_is_esc = is_escaped
    if is_escaped and _looks_like_json_object_open(
        text, q, is_escaped=True, nl_bs=nl_bs
    ):
      matched_obj = True
      obj_is_esc = True
    elif _looks_like_json_object_open(text, q, is_escaped=False, nl_bs=nl_bs):
      matched_obj = True
      obj_is_esc = False
    if matched_obj:
      obj_low_zero = (
          max(
              2,
              _escaped_quote_mod_and_period(lead_bs)[2] if lead_bs > 0 else 2,
          )
          if obj_is_esc
          else 0
      )
      m_close = _resolve_json_object_close_pos(
          text,
          q,
          is_escaped=obj_is_esc,
          low_zero=obj_low_zero,
          nl_bs=nl_bs,
          brace_index_cache=brace_index_cache,
      )
      if m_close is None:
        return True
      if not allow_prose_after_brace:
        return False
      return _is_balanced_outer_prose_after_brace(
          text,
          m_close + 1,
          quote_char=quote_char,
          is_escaped=is_escaped,
          lead_bs=lead_bs,
          nl_bs=nl_bs,
          prose_memo=prose_memo,
          brace_index_cache=brace_index_cache,
      )
  return False


def _is_plausible_json_container_start(
    text: str,
    pos: int,
    *,
    is_escaped: bool,
    nl_bs: int = 1,
) -> bool:
  """Returns True when ``{`` or ``[`` at ``pos`` starts a JSON container."""
  n = len(text)
  if pos >= n or text[pos] not in ("{", "["):
    return False
  ch = text[pos]
  k = pos + 1
  while k < n:
    c = text[k]
    if c in (" ", "\t", "\r", "\n"):
      k += 1
      continue
    if is_escaped and c == "\\":
      bs = 0
      while k + bs < n and text[k + bs] == "\\":
        bs += 1
      if (
          (bs == 1 or bs == nl_bs)
          and k + bs < n
          and text[k + bs] in ("t", "r", "n")
      ):
        k += bs + 1
        continue
      return bs % 2 == 1 and k + bs < n and text[k + bs] in ('"', "'")
    break
  if k >= n:
    return False
  nc = text[k]
  if ch == "{":
    return nc in ("}", "{", "[", '"', "'")
  return (
      nc in ("]", "{", "[", '"', "'", "-")
      or nc.isdigit()
      or text.startswith(("true", "false", "null"), k)
  )


def _is_json_multiline_str_boundary(
    text: str,
    ls: int,
    *,
    is_escaped: bool,
    nl_bs: int = 1,
) -> bool:
  """Returns True when line start ``ls`` starts a JSON structural boundary."""
  n = len(text)
  if ls >= n:
    return True
  lch = text[ls]
  if lch in ("}", "]"):
    return _is_outer_json_after_brace(
        text,
        ls + 1,
        is_escaped=is_escaped,
        nl_bs=nl_bs,
        allow_open_brace=False,
        allow_open_bracket=False,
    )
  if lch in ('"', "'") and _quote_opens_kv_at(
      text, ls, escaped_dq=False, allow_semicolon_key=True
  ):
    return True
  if is_escaped and lch == "\\":
    bs = 0
    while ls + bs < n and text[ls + bs] == "\\":
      bs += 1
    if (
        bs % 2 == 1
        and ls + bs < n
        and text[ls + bs] == '"'
        and _quote_opens_kv_at(
            text, ls + bs - 1, escaped_dq=True, allow_semicolon_key=True
        )
    ):
      return True
  if lch == "{":
    if _looks_like_json_object_open(
        text, ls, is_escaped=False, nl_bs=nl_bs
    ) or (
        is_escaped
        and _looks_like_json_object_open(text, ls, is_escaped=True, nl_bs=nl_bs)
    ):
      return True
  return False


def _build_json_brace_index(
    text: str,
    *,
    is_escaped: bool,
    low_zero: int = 0,
) -> tuple[list[int], dict[int, int]]:
  """Builds per-index brace depth and matching close positions in O(N)."""
  n = len(text)
  depth_at = [0] * n
  close_brace: dict[int, int] = {}
  brace_stack: list[int] = []
  bracket_stack: list[int] = []
  unclosed_dq_until = 0
  unclosed_sq_until = 0
  unclosed_ml_dq_until = 0
  i = 0
  if not is_escaped:
    while i < n:
      depth = len(brace_stack) + len(bracket_stack)
      depth_at[i] = depth
      c = text[i]
      if c == "\\":
        if i + 1 < n and text[i + 1] not in ("\r", "\n"):
          depth_at[i + 1] = depth
          i += 2
        else:
          i += 1
        continue
      if c == "'":
        if i == 0 or not text[i - 1].isalnum():
          if i >= unclosed_sq_until:
            p = i + 1
            q_end = -1
            while p < n:
              ch = text[p]
              if ch in ("\r", "\n", '"'):
                break
              if ch == "\\":
                if p + 1 < n and text[p + 1] not in ("\r", "\n"):
                  p += 2
                else:
                  p += 1
                continue
              if ch == "'":
                q_end = p + 1
                break
              p += 1
            if q_end != -1:
              depth_at[i:q_end] = [depth] * (q_end - i)
              i = q_end
              continue
            unclosed_sq_until = p
        i += 1
        continue
      if c == '"':
        if depth >= 2 or (depth == 1 and _preceded_by_colon(text, i - 1)):
          if i >= unclosed_ml_dq_until:
            p = i + 1
            q_end = -1
            stop_pos = n
            while p < n:
              ch = text[p]
              if ch in ("\r", "\n"):
                ls = p + 1
                while ls < n and text[ls] in (" ", "\t", "\r", "\n"):
                  ls += 1
                if ls >= n or _is_json_multiline_str_boundary(
                    text, ls, is_escaped=False
                ):
                  stop_pos = ls
                  break
                p = ls
                continue
              if ch == "\\":
                if p + 1 < n and text[p + 1] not in ("\r", "\n"):
                  p += 2
                else:
                  p += 1
                continue
              if ch == '"':
                q_end = p + 1
                break
              p += 1
            if q_end != -1:
              depth_at[i:q_end] = [depth] * (q_end - i)
              i = q_end
              continue
            unclosed_ml_dq_until = stop_pos
          i += 1
          continue
        if i >= unclosed_dq_until:
          p = i + 1
          q_end = -1
          while p < n:
            ch = text[p]
            if ch in ("\r", "\n"):
              break
            if ch == "\\":
              if p + 1 < n and text[p + 1] not in ("\r", "\n"):
                p += 2
              else:
                p += 1
              continue
            if ch == '"':
              q_end = p + 1
              break
            p += 1
          if q_end != -1:
            depth_at[i:q_end] = [depth] * (q_end - i)
            i = q_end
            continue
          unclosed_dq_until = p
        i += 1
        continue
      if c == "{":
        brace_stack.append(i)
      elif c == "}" and brace_stack:
        close_brace[brace_stack.pop()] = i
      elif c == "[":
        bracket_stack.append(i)
      elif c == "]" and bracket_stack:
        close_brace[bracket_stack.pop()] = i
      i += 1
    return depth_at, close_brace
  close_mod = low_zero - 1
  period = low_zero * 2
  nl_bs_est = max(1, low_zero // 2)

  def _skip_escaped_ws(pos: int) -> int:
    ls = pos
    while ls < n:
      c_ws = text[ls]
      if c_ws in (" ", "\t", "\r", "\n"):
        ls += 1
        continue
      if c_ws == "\\":
        bs_ws = 0
        while ls + bs_ws < n and text[ls + bs_ws] == "\\":
          bs_ws += 1
        if (
            bs_ws in (1, nl_bs_est, low_zero)
            and ls + bs_ws < n
            and text[ls + bs_ws] in ("n", "r", "t")
        ):
          ls += bs_ws + 1
          continue
      break
    return ls

  while i < n:
    depth = len(brace_stack) + len(bracket_stack)
    depth_at[i] = depth
    c = text[i]
    if c == "\\":
      bs = 0
      while i + bs < n and text[i + bs] == "\\":
        bs += 1
      if i + bs < n and text[i + bs] == '"':
        if low_zero >= 2 and bs % period == close_mod:
          if depth >= 2 or (depth == 1 and _preceded_by_colon(text, i - 1)):
            if i >= unclosed_ml_dq_until:
              p = i + bs + 1
              q_end = -1
              stop_pos = n
              while p < n:
                ch = text[p]
                if ch == '"':
                  stop_pos = p
                  break
                if ch in ("\r", "\n"):
                  ls = _skip_escaped_ws(p + 1)
                  if ls >= n or _is_json_multiline_str_boundary(
                      text, ls, is_escaped=True, nl_bs=nl_bs_est
                  ):
                    stop_pos = ls
                    break
                  p = ls
                  continue
                if ch == "\\":
                  bs_c = 0
                  while p + bs_c < n and text[p + bs_c] == "\\":
                    bs_c += 1
                  if p + bs_c < n and text[p + bs_c] == '"':
                    if bs_c % period == close_mod:
                      q_end = p + bs_c + 1
                      break
                    if ((bs_c + 1) & -(bs_c + 1)) < low_zero:
                      stop_pos = p
                      break
                    p += bs_c + 1
                    continue
                  if (
                      bs_c in (1, nl_bs_est, low_zero)
                      and p + bs_c < n
                      and text[p + bs_c] in ("n", "r")
                  ):
                    ls = _skip_escaped_ws(p + bs_c + 1)
                    if ls >= n or _is_json_multiline_str_boundary(
                        text, ls, is_escaped=True, nl_bs=nl_bs_est
                    ):
                      stop_pos = ls
                      break
                    p = ls
                    continue
                  p += max(1, bs_c)
                  continue
                p += 1
              if q_end != -1:
                depth_at[i:q_end] = [depth] * (q_end - i)
                i = q_end
                continue
              unclosed_ml_dq_until = stop_pos
          elif i >= unclosed_dq_until:
            p = i + bs + 1
            q_end = -1
            while p < n:
              ch = text[p]
              if ch in ("\r", "\n", '"'):
                break
              if ch == "\\":
                bs_c = 0
                while p + bs_c < n and text[p + bs_c] == "\\":
                  bs_c += 1
                if p + bs_c < n and text[p + bs_c] == '"':
                  if bs_c % period == close_mod:
                    q_end = p + bs_c + 1
                    break
                  if ((bs_c + 1) & -(bs_c + 1)) < low_zero:
                    break
                  p += bs_c + 1
                  continue
                p += max(1, bs_c)
                continue
              p += 1
            if q_end != -1:
              depth_at[i:q_end] = [depth] * (q_end - i)
              i = q_end
              continue
            unclosed_dq_until = p
        end = i + bs + 1
        depth_at[i:end] = [depth] * (end - i)
        i = end
        continue
      if i + bs < n and text[i + bs] == "'":
        if low_zero >= 2 and (
            bs % period == close_mod or (low_zero == 2 and bs == 1)
        ):
          if i >= unclosed_sq_until:
            p = i + bs + 1
            q_end = -1
            while p < n:
              ch = text[p]
              if ch in ("\r", "\n", '"'):
                break
              if ch == "\\":
                bs_c = 0
                while p + bs_c < n and text[p + bs_c] == "\\":
                  bs_c += 1
                if p + bs_c < n and text[p + bs_c] == "'":
                  if bs_c % period == close_mod or (
                      low_zero == 2 and bs_c == 1
                  ):
                    q_end = p + bs_c + 1
                    break
                  p += bs_c + 1
                  continue
                if p + bs_c < n and text[p + bs_c] == '"':
                  if ((bs_c + 1) & -(bs_c + 1)) <= low_zero:
                    break
                  p += bs_c + 1
                  continue
                p += max(1, bs_c)
                continue
              p += 1
            if q_end != -1:
              depth_at[i:q_end] = [depth] * (q_end - i)
              i = q_end
              continue
            unclosed_sq_until = p
        end = i + bs + 1
        depth_at[i:end] = [depth] * (end - i)
        i = end
        continue
      end = i + max(1, bs)
      depth_at[i:end] = [depth] * (end - i)
      i = end
      continue
    if c == "'":
      if i == 0 or not text[i - 1].isalnum():
        if i >= unclosed_sq_until:
          p = i + 1
          q_end = -1
          while p < n:
            ch = text[p]
            if ch in ("\r", "\n", '"'):
              break
            if ch == "\\":
              bs_c = 0
              while p + bs_c < n and text[p + bs_c] == "\\":
                bs_c += 1
              if p + bs_c < n and text[p + bs_c] == '"':
                break
              if p + bs_c < n and text[p + bs_c] == "'":
                if bs_c % 2 == 1:
                  break
                q_end = p + bs_c + 1
                break
              p += max(1, bs_c)
              continue
            if ch == "'":
              q_end = p + 1
              break
            p += 1
          if q_end != -1:
            depth_at[i:q_end] = [depth] * (q_end - i)
            i = q_end
            continue
          unclosed_sq_until = p
      i += 1
      continue
    if c == "{":
      brace_stack.append(i)
    elif c == "}" and brace_stack:
      close_brace[brace_stack.pop()] = i
    elif c == "[":
      bracket_stack.append(i)
    elif c == "]" and bracket_stack:
      close_brace[bracket_stack.pop()] = i
    i += 1
  return depth_at, close_brace


def _find_balanced_json_object_close_at(
    text: str,
    obj_start: int,
    *,
    is_escaped: bool,
    low_zero: int,
    nl_bs: int,
) -> int | None:
  """Finds the matching close brace for a JSON object at ``obj_start``."""
  cache = _JSON_OBJ_CLOSE_CACHE.get()
  sub: dict[int, int] | None = None
  if cache is not None:
    cache_key = (is_escaped, low_zero)
    sub = cache.get(cache_key)
    if sub is None:
      sub = {}
      cache[cache_key] = sub
    cached = sub.get(obj_start)
    if cached is not None:
      return None if cached < 0 else cached
  n = len(text)
  brace_stack = [obj_start]
  unclosed_dq_until = -1
  unclosed_ml_dq_until = -1
  unclosed_sq_until = -1
  unclosed_esq_until = -1
  after_raw_nl = False
  close_mod = low_zero - 1 if low_zero >= 2 else -1
  period = low_zero * 2 if low_zero >= 2 else 0

  def _stops_string_scan_at(pos: int) -> bool:
    ch = text[pos]
    if ch == "{":
      return _looks_like_json_object_open(
          text, pos, is_escaped=False, nl_bs=nl_bs
      ) or (
          is_escaped
          and _looks_like_json_object_open(
              text, pos, is_escaped=True, nl_bs=nl_bs
          )
      )
    if ch == ",":
      arr_pos = pos + 1
      while arr_pos < n and text[arr_pos] in (" ", "\t", "\r", "\n"):
        arr_pos += 1
      return (
          arr_pos < n
          and text[arr_pos] == "["
          and _is_plausible_json_container_start(
              text, arr_pos, is_escaped=is_escaped, nl_bs=nl_bs
          )
      )
    return False

  i = obj_start + 1
  while i < n:
    c = text[i]
    if c in ("\r", "\n"):
      after_raw_nl = True
      i += 1
      continue
    if c in (" ", "\t"):
      i += 1
      continue
    was_after_raw_nl = after_raw_nl
    after_raw_nl = False
    if c == "{":
      if was_after_raw_nl and (
          _looks_like_json_object_open(text, i, is_escaped=False, nl_bs=nl_bs)
          or (
              is_escaped
              and _looks_like_json_object_open(
                  text, i, is_escaped=True, nl_bs=nl_bs
              )
          )
      ):
        if sub is not None:
          for open_i in brace_stack:
            sub[open_i] = -1
        return None
      brace_stack.append(i)
      i += 1
      continue
    if c == "}":
      open_i = brace_stack.pop()
      if sub is not None:
        sub[open_i] = i
      if not brace_stack:
        return i
      i += 1
      continue
    if c == "'" and (i == 0 or not text[i - 1].isalnum()):
      if i < unclosed_sq_until:
        i += 1
        continue
      j = i + 1
      closed = False
      while j < n:
        cj = text[j]
        if cj in ("\r", "\n") or (is_escaped and cj == '"'):
          break
        if cj in ("{", ",") and _stops_string_scan_at(j):
          break
        if cj == "\\":
          if is_escaped and low_zero >= 2:
            bs_c = 0
            while j + bs_c < n and text[j + bs_c] == "\\":
              bs_c += 1
            if j + bs_c < n and text[j + bs_c] == '"':
              if (
                  bs_c % period == close_mod
                  or ((bs_c + 1) & -(bs_c + 1)) < low_zero
              ):
                break
              j += bs_c + 1
              continue
            if j + bs_c < n and text[j + bs_c] == "'":
              j += bs_c + 1 if bs_c % 2 == 1 else bs_c
              continue
            j += max(1, bs_c)
            continue
          j += 2 if j + 1 < n and text[j + 1] not in ("\r", "\n") else 1
          continue
        if cj == "'":
          i = j + 1
          closed = True
          break
        j += 1
      if closed:
        continue
      unclosed_sq_until = j
      i += 1
      continue
    if not is_escaped:
      if c == "\\":
        i += 2 if i + 1 < n and text[i + 1] not in ("\r", "\n") else 1
        continue
      if c == '"':
        if i < unclosed_dq_until:
          i += 1
          continue
        j = i + 1
        closed = False
        hit_nl = False
        while j < n:
          cj = text[j]
          if cj in ("\r", "\n"):
            hit_nl = True
            break
          if cj in ("{", ",") and _stops_string_scan_at(j):
            break
          if cj == "\\":
            j += 2 if j + 1 < n and text[j + 1] not in ("\r", "\n") else 1
            continue
          if cj == '"':
            i = j + 1
            closed = True
            break
          j += 1
        if closed:
          continue
        unclosed_dq_until = j
        if hit_nl and i >= unclosed_ml_dq_until:
          ml_after_nl = True
          j += 1
          while j < n:
            cj = text[j]
            if cj in ("\r", "\n"):
              ml_after_nl = True
              j += 1
              continue
            if ml_after_nl:
              if cj in (" ", "\t"):
                j += 1
                continue
              ml_after_nl = False
              if _is_json_multiline_str_boundary(
                  text, j, is_escaped=is_escaped, nl_bs=nl_bs
              ):
                break
            if cj in ("{", ",") and _stops_string_scan_at(j):
              break
            if cj == "\\":
              j += 2 if j + 1 < n and text[j + 1] not in ("\r", "\n") else 1
              continue
            if cj == '"':
              i = j + 1
              closed = True
              break
            j += 1
          if closed:
            continue
          unclosed_ml_dq_until = j
        i += 1
        continue
    elif c == "\\" and low_zero >= 2:
      bs = 0
      while i + bs < n and text[i + bs] == "\\":
        bs += 1
      if i + bs < n and text[i + bs] == '"' and bs % period == close_mod:
        if i < unclosed_dq_until:
          i += bs + 1
          continue
        j = i + bs + 1
        closed = False
        hit_nl = False
        while j < n:
          cj = text[j]
          if cj in ("\r", "\n"):
            hit_nl = True
            break
          if cj == '"':
            break
          if cj in ("{", ",") and _stops_string_scan_at(j):
            break
          if cj == "\\":
            bs_c = 0
            while j + bs_c < n and text[j + bs_c] == "\\":
              bs_c += 1
            if j + bs_c < n and text[j + bs_c] == '"':
              if bs_c % period == close_mod:
                i = j + bs_c + 1
                closed = True
                break
              if ((bs_c + 1) & -(bs_c + 1)) < low_zero:
                break
              j += bs_c + 1
              continue
            j += max(1, bs_c)
            continue
          j += 1
        if closed:
          continue
        unclosed_dq_until = j
        if hit_nl and i >= unclosed_ml_dq_until:
          ml_after_nl = True
          j += 1
          while j < n:
            cj = text[j]
            if cj in ("\r", "\n"):
              ml_after_nl = True
              j += 1
              continue
            if ml_after_nl:
              if cj in (" ", "\t"):
                j += 1
                continue
              ml_after_nl = False
              if _is_json_multiline_str_boundary(
                  text, j, is_escaped=is_escaped, nl_bs=nl_bs
              ):
                break
            if cj == '"':
              break
            if cj in ("{", ",") and _stops_string_scan_at(j):
              break
            if cj == "\\":
              bs_c = 0
              while j + bs_c < n and text[j + bs_c] == "\\":
                bs_c += 1
              if j + bs_c < n and text[j + bs_c] == '"':
                if bs_c % period == close_mod:
                  i = j + bs_c + 1
                  closed = True
                  break
                if ((bs_c + 1) & -(bs_c + 1)) < low_zero:
                  break
                j += bs_c + 1
                continue
              j += max(1, bs_c)
              continue
            j += 1
          if closed:
            continue
          unclosed_ml_dq_until = j
        i += bs + 1
        continue
      if i + bs < n and text[i + bs] == "'" and bs % period == close_mod:
        if i < unclosed_esq_until:
          i += bs + 1
          continue
        j = i + bs + 1
        closed = False
        while j < n:
          cj = text[j]
          if cj in ("\r", "\n", '"', "'"):
            break
          if cj in ("{", ",") and _stops_string_scan_at(j):
            break
          if cj == "\\":
            bs_c = 0
            while j + bs_c < n and text[j + bs_c] == "\\":
              bs_c += 1
            if j + bs_c < n and text[j + bs_c] == "'":
              if bs_c % period == close_mod:
                i = j + bs_c + 1
                closed = True
                break
              if ((bs_c + 1) & -(bs_c + 1)) < low_zero:
                break
              j += bs_c + 1
              continue
            if j + bs_c < n and text[j + bs_c] == '"':
              if (
                  bs_c % period == close_mod
                  or ((bs_c + 1) & -(bs_c + 1)) < low_zero
              ):
                break
              j += bs_c + 1
              continue
            j += max(1, bs_c)
            continue
          j += 1
        if closed:
          continue
        unclosed_esq_until = j
        i += bs + 1
        continue
      if i + bs < n and text[i + bs] == '"':
        i += bs + 1
      elif i + bs < n and text[i + bs] == "'" and bs % 2 == 1:
        i += bs + 1
      else:
        i += max(1, bs)
      continue
    i += 1
  if sub is not None:
    for open_i in brace_stack:
      sub[open_i] = -1
  return None


def _find_json_member_string_end(
    text: str,
    val_start: int,
    val_end: int,
    replacement: str,
    *,
    json_close_fail_from: dict[tuple[bool, int, str, int], int] | None = None,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
    prose_memo: dict[tuple[bool, int, str], dict[int, bool]] | None = None,
    allow_comma_obj_fallback: bool = False,
    out_state: dict[str, int | bool] | None = None,
) -> int | None:
  """Extends a prematurely closed JSON string value to its true member end."""
  n = len(text)
  if val_start >= n or val_end >= n:
    return None
  first_ch = text[val_start]
  if first_ch in ('"', "'"):
    if replacement != f"{first_ch}[REDACTED]{first_ch}":
      return None
    is_escaped = False
    lead_bs = 0
    quote_char = first_ch
    close_mod = period = low_zero = 0
    nl_bs = 1
  elif first_ch == "\\":
    lead_bs = 0
    while val_start + lead_bs < n and text[val_start + lead_bs] == "\\":
      lead_bs += 1
    if (
        lead_bs % 2 != 1
        or val_start + lead_bs >= n
        or text[val_start + lead_bs] not in ('"', "'")
    ):
      return None
    quote_char = text[val_start + lead_bs]
    delim = "\\" * lead_bs + quote_char
    if replacement != f"{delim}[REDACTED]{delim}":
      return None
    is_escaped = True
    close_mod, period, low_zero = _escaped_quote_mod_and_period(lead_bs)
    nl_bs = max(1, low_zero // 2)
  else:
    return None
  brace_key = (is_escaped, low_zero)
  if brace_index_cache is None:
    brace_index_cache = {}
  brace_index = brace_index_cache.get(brace_key)
  if brace_index is None:
    brace_index = _build_json_brace_index(
        text, is_escaped=is_escaped, low_zero=low_zero
    )
    brace_index_cache[brace_key] = brace_index
  depth_at, close_brace = brace_index
  if _is_valid_json_member_end(
      text,
      val_end,
      is_escaped=is_escaped,
      nl_bs=nl_bs,
      allow_prose_after_brace=True,
      quote_char=quote_char,
      lead_bs=lead_bs,
      prose_memo=prose_memo,
      brace_index_cache=brace_index_cache,
  ):
    return None
  if out_state is not None:
    out_state["extension_attempted"] = True
  cur_depth = depth_at[val_end]
  dkey = (is_escaped, low_zero, quote_char, cur_depth)
  if json_close_fail_from is not None and val_end < json_close_fail_from.get(
      dkey, 0
  ):
    return None
  segments: list[tuple[tuple[bool, int, str, int], int]] = []

  def _record_fail(stop: int) -> None:
    if json_close_fail_from is None:
      return
    for seg_key, seg_stop in segments:
      if seg_stop <= stop:
        if seg_stop > json_close_fail_from.get(seg_key, 0):
          json_close_fail_from[seg_key] = seg_stop
      else:
        if stop > json_close_fail_from.get(seg_key, 0):
          json_close_fail_from[seg_key] = stop
        return
    if stop > json_close_fail_from.get(dkey, 0):
      json_close_fail_from[dkey] = stop

  def _sync_depth(pos: int) -> bool:
    nonlocal cur_depth, dkey
    if pos >= n:
      return True
    next_depth = depth_at[pos]
    if next_depth == cur_depth:
      return True
    segments.append((dkey, pos))
    cur_depth = next_depth
    dkey = (is_escaped, low_zero, quote_char, cur_depth)
    if json_close_fail_from is not None and pos < json_close_fail_from.get(
        dkey, 0
    ):
      _record_fail(pos)
      return False
    return True

  last_comma_obj_cand_end: int | None = None

  def _aborts_at_outer_brace(pos: int, *, brace_is_escaped: bool) -> bool:
    if _is_outer_json_after_brace(
        text,
        pos + 1,
        is_escaped=brace_is_escaped,
        allow_sensitive_header=True,
        allow_open_brace=False,
        nl_bs=nl_bs if brace_is_escaped else 1,
    ):
      return True
    if _is_outer_json_after_brace(
        text,
        pos + 1,
        is_escaped=brace_is_escaped,
        allow_sensitive_header=False,
        allow_open_brace=True,
        nl_bs=nl_bs if brace_is_escaped else 1,
    ):
      return _is_balanced_outer_prose_after_brace(
          text,
          pos + 1,
          quote_char=quote_char,
          is_escaped=is_escaped,
          lead_bs=lead_bs,
          nl_bs=nl_bs,
          prose_memo=prose_memo,
          brace_index_cache=brace_index_cache,
      )
    return False

  def _is_comma_before_json_object(pos: int) -> bool:
    p = pos
    while p < n and text[p] in (" ", "\t", "\r", "\n"):
      p += 1
    if p >= n or text[p] != ",":
      return False
    p += 1
    while p < n:
      ch = text[p]
      if ch in (" ", "\t", "\r", "\n"):
        p += 1
        continue
      if is_escaped and ch == "\\":
        bs = 0
        while p + bs < n and text[p + bs] == "\\":
          bs += 1
        if bs % 2 == 1 and p + bs < n and text[p + bs] in ("n", "r"):
          p += bs + 1
          continue
      break
    if p >= n:
      return True
    if text[p] != "{":
      return False
    return _looks_like_json_object_open(
        text, p, is_escaped=is_escaped, nl_bs=nl_bs
    ) or (
        is_escaped
        and _looks_like_json_object_open(text, p, is_escaped=False, nl_bs=nl_bs)
    )

  err_checked_until: int | None = None
  err_marker_found = False

  def _has_critical_error_up_to(end_pos: int) -> bool:
    nonlocal err_checked_until, err_marker_found
    if err_marker_found:
      return True
    scan_from = val_start if err_checked_until is None else err_checked_until
    if end_pos <= scan_from:
      return False
    if (
        _search_valid_critical_error_marker(text, scan_from, end_pos)
        is not None
    ):
      err_marker_found = True
    err_checked_until = end_pos
    return err_marker_found

  if val_end is not None:
    comma_pos = val_end
    while comma_pos < len(text) and text[comma_pos] in (
        " ",
        "\t",
        "\r",
        "\n",
    ):
      comma_pos += 1
    if (
        comma_pos < len(text)
        and text[comma_pos] == ","
        and _is_comma_before_json_object(comma_pos)
    ):
      last_comma_obj_cand_end = val_end
      if (
          not allow_comma_obj_fallback
          and out_state is not None
          and not _has_critical_error_up_to(val_end)
      ):
        out_state["comma_fallback"] = val_end

  def _comma_obj_fallback() -> int | None:
    if (
        allow_comma_obj_fallback
        and last_comma_obj_cand_end is not None
        and _search_valid_critical_error_marker(
            text, val_end, last_comma_obj_cand_end
        )
        is None
    ):
      return last_comma_obj_cand_end
    return None

  if not is_escaped:
    cursor = val_end
    after_raw_nl = False
    while cursor < n:
      c = text[cursor]
      if c in ("\r", "\n"):
        after_raw_nl = True
        cursor += 1
        continue
      if c in (" ", "\t"):
        cursor += 1
        continue
      was_after_raw_nl = after_raw_nl
      after_raw_nl = False
      if c == "\\":
        cursor += (
            2 if cursor + 1 < n and text[cursor + 1] not in ("\r", "\n") else 1
        )
        continue
      if c in ("{", "["):
        if (
            c == "{"
            and was_after_raw_nl
            and _looks_like_json_object_open(
                text, cursor, is_escaped=False, nl_bs=nl_bs
            )
        ):
          m_close = close_brace.get(cursor)
          if m_close is None:
            m_close = _find_balanced_json_object_close_at(
                text,
                cursor,
                is_escaped=False,
                low_zero=low_zero,
                nl_bs=nl_bs,
            )
          if m_close is not None and not _is_balanced_outer_prose_after_brace(
              text,
              m_close + 1,
              quote_char=quote_char,
              is_escaped=is_escaped,
              lead_bs=lead_bs,
              nl_bs=nl_bs,
              prose_memo=prose_memo,
              brace_index_cache=brace_index_cache,
          ):
            cursor = m_close + 1
            if not _sync_depth(cursor):
              return None
            continue
          fallback_end = _comma_obj_fallback()
          if fallback_end is not None:
            return fallback_end
          _record_fail(cursor)
          return None
        if _is_plausible_json_container_start(
            text, cursor, is_escaped=False, nl_bs=nl_bs
        ):
          match_close = close_brace.get(cursor)
          if match_close is not None:
            cursor = match_close + 1
            if not _sync_depth(cursor):
              return None
            continue
          if c == "{" and _looks_like_json_object_open(
              text, cursor, is_escaped=False, nl_bs=nl_bs
          ):
            fallback_close = _find_balanced_json_object_close_at(
                text,
                cursor,
                is_escaped=is_escaped,
                low_zero=low_zero,
                nl_bs=nl_bs,
            )
            if fallback_close is not None:
              cursor = fallback_close + 1
              if not _sync_depth(cursor):
                return None
              continue
            fallback_end = _comma_obj_fallback()
            if fallback_end is not None:
              return fallback_end
            _record_fail(cursor)
            return None
        cursor += 1
        if not _sync_depth(cursor):
          return None
        continue
      if c in ("}", "]"):
        if _aborts_at_outer_brace(cursor, brace_is_escaped=False):
          _record_fail(cursor)
          return None
        cursor += 1
        if not _sync_depth(cursor):
          return None
        continue
      if c == "," and _is_json_comma_member_sep(
          text, cursor, is_escaped_dq=is_escaped
      ):
        _record_fail(cursor)
        return None
      if c == quote_char:
        cand_end = cursor + 1
        if _is_valid_json_member_end(
            text,
            cand_end,
            is_escaped=False,
            brace_index_cache=brace_index_cache,
            allow_prose_after_brace=True,
            quote_char=quote_char,
            lead_bs=lead_bs,
            prose_memo=prose_memo,
        ):
          err_m = _search_valid_critical_error_marker(text, val_end, cand_end)
          if err_m is not None:
            _record_fail(err_m.start())
            return None
          return cand_end
        if _is_comma_before_json_object(cand_end):
          last_comma_obj_cand_end = cand_end
          if (
              not allow_comma_obj_fallback
              and out_state is not None
              and not _has_critical_error_up_to(cand_end)
          ):
            out_state["comma_fallback"] = cand_end
      cursor += 1
    fallback_end = _comma_obj_fallback()
    if fallback_end is not None:
      return fallback_end
    _record_fail(n)
    return None
  cursor = val_end
  after_raw_nl = False
  while cursor < n:
    c = text[cursor]
    if c in ("\r", "\n"):
      after_raw_nl = True
      cursor += 1
      continue
    if c in (" ", "\t"):
      cursor += 1
      continue
    was_after_raw_nl = after_raw_nl
    after_raw_nl = False
    if c == '"' and quote_char == '"':
      _record_fail(cursor)
      return None
    if c in ("{", "["):
      if (
          c == "{"
          and was_after_raw_nl
          and (
              _looks_like_json_object_open(
                  text, cursor, is_escaped=True, nl_bs=nl_bs
              )
              or _looks_like_json_object_open(text, cursor, is_escaped=False)
          )
      ):
        m_close = close_brace.get(cursor)
        if m_close is None:
          m_close = _find_balanced_json_object_close_at(
              text,
              cursor,
              is_escaped=(
                  is_escaped
                  and _looks_like_json_object_open(
                      text, cursor, is_escaped=True, nl_bs=nl_bs
                  )
              ),
              low_zero=low_zero,
              nl_bs=nl_bs,
          )
        if m_close is not None and not _is_balanced_outer_prose_after_brace(
            text,
            m_close + 1,
            quote_char=quote_char,
            is_escaped=is_escaped,
            lead_bs=lead_bs,
            nl_bs=nl_bs,
            prose_memo=prose_memo,
            brace_index_cache=brace_index_cache,
        ):
          cursor = m_close + 1
          if not _sync_depth(cursor):
            return None
          continue
        fallback_end = _comma_obj_fallback()
        if fallback_end is not None:
          return fallback_end
        _record_fail(cursor)
        return None
      if _is_plausible_json_container_start(
          text, cursor, is_escaped=True, nl_bs=nl_bs
      ):
        match_close = close_brace.get(cursor)
        if match_close is not None:
          cursor = match_close + 1
          if not _sync_depth(cursor):
            return None
          continue
        if c == "{" and _looks_like_json_object_open(
            text, cursor, is_escaped=True, nl_bs=nl_bs
        ):
          fallback_close = _find_balanced_json_object_close_at(
              text,
              cursor,
              is_escaped=is_escaped,
              low_zero=low_zero,
              nl_bs=nl_bs,
          )
          if fallback_close is not None:
            cursor = fallback_close + 1
            if not _sync_depth(cursor):
              return None
            continue
          fallback_end = _comma_obj_fallback()
          if fallback_end is not None:
            return fallback_end
          _record_fail(cursor)
          return None
      cursor += 1
      if not _sync_depth(cursor):
        return None
      continue
    if c in ("}", "]"):
      if _aborts_at_outer_brace(cursor, brace_is_escaped=True):
        _record_fail(cursor)
        return None
      cursor += 1
      if not _sync_depth(cursor):
        return None
      continue
    if c == "," and _is_json_comma_member_sep(
        text, cursor, is_escaped_dq=is_escaped, nl_bs=nl_bs
    ):
      _record_fail(cursor)
      return None
    if c == "\\":
      bs = 0
      while cursor + bs < n and text[cursor + bs] == "\\":
        bs += 1
      if cursor + bs < n and text[cursor + bs] == quote_char:
        if bs % period == close_mod:
          cand_end = cursor + bs + 1
          if _is_valid_json_member_end(
              text,
              cand_end,
              is_escaped=True,
              nl_bs=nl_bs,
              brace_index_cache=brace_index_cache,
              allow_prose_after_brace=True,
              quote_char=quote_char,
              lead_bs=lead_bs,
              prose_memo=prose_memo,
          ):
            err_m = _search_valid_critical_error_marker(text, val_end, cand_end)
            if err_m is not None:
              _record_fail(err_m.start())
              return None
            return cand_end
          if _is_comma_before_json_object(cand_end):
            last_comma_obj_cand_end = cand_end
            if (
                not allow_comma_obj_fallback
                and out_state is not None
                and not _has_critical_error_up_to(cand_end)
            ):
              out_state["comma_fallback"] = cand_end
        elif ((bs + 1) & -(bs + 1)) < low_zero:
          _record_fail(cursor + bs)
          return None
        cursor += bs + 1
        continue
      cursor += max(1, bs)
      continue
    cursor += 1
  fallback_end = _comma_obj_fallback()
  if fallback_end is not None:
    return fallback_end
  _record_fail(n)
  return None


def _try_redact_sensitive_kv(
    text: str,
    matched_key: str,
    conn_text: str,
    val_start: int,
    nl_count: int,
    *,
    is_quoted_key: bool = False,
    in_json_object: bool = False,
    key_lead_bs: int = 0,
    enclosing_fail_from: dict[tuple[bool, int, str], int] | None = None,
    json_close_fail_from: dict[tuple[bool, int, str, int], int] | None = None,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
    prose_memo: dict[tuple[bool, int, str], dict[int, bool]] | None = None,
    cookie_edq_memo: CookieEdqMemo | None = None,
    cookie_mid_seg_cache: CookieMidSegCache | None = None,
    cookie_chain_cache: CookieChainCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> tuple[int, str | None] | None:
  """Consumes a sensitive KV value at ``val_start``.

  Returns ``(val_end, replacement)`` where ``replacement`` is ``None`` if the
  value is a safe diagnostic scalar to keep verbatim, or ``None`` if no value
  should be consumed at ``val_start``.
  """
  n = len(text)
  next_char = text[val_start] if val_start < n else ""
  is_container = next_char in ("{", "[", "(")
  allow_multiline_json_scalar = (
      is_quoted_key
      and _is_json_colon_connector(conn_text)
      and (
          in_json_object
          or _JSON_SCALAR_START_RE.match(text, val_start) is not None
      )
  )
  allow_blank_line_literal = (
      _QUOTED_STRUCTURAL_CONN_RE.fullmatch(conn_text) is not None
      and _JSON_BOOL_OR_NULL_RE.match(text, val_start) is not None
  )
  if (
      nl_count >= 2
      and not allow_multiline_json_scalar
      and not allow_blank_line_literal
      and next_char not in ('"', "'", "{", "[", "(")
      and not _starts_with_odd_escaped_quote(text, val_start)
  ):
    return None
  is_same_line_quoted_child = (
      nl_count == 0
      and not is_quoted_key
      and _is_json_colon_connector(conn_text)
      and (
          next_char in ('"', "'")
          or _starts_with_odd_escaped_quote(text, val_start)
      )
  )
  is_cookie_key = (
      "cookie" in matched_key.lower()
      and _is_cookie_header_key_norm(_normalize_key_name(matched_key))
  )
  is_set_cookie = False
  is_cookie_quoted_lead = False
  lead_quoted_end: int | None = None
  lead_line_ctx: tuple[bool, bool, bool] | None = None
  lead_unclosed_sq = False
  lead_unclosed_dq = False
  lead_cache: dict[tuple[int, bool], int | None] | None = None
  lead_ext_flag_cache: dict[tuple[int, int, bool], bool] | None = None
  lead_cont_cache: (
      dict[tuple[int, bool], tuple[int, str | None] | None] | None
  ) = None
  lead_chain_cache: CookieChainCache = (
      cookie_chain_cache if cookie_chain_cache is not None else {}
  )
  lead_non_prose_cache: dict[tuple[int, int, bool], bool] | None = None
  lead_scrubbed_cont_cache: (
      dict[tuple[int, int, bool], tuple[str, str, str | None]] | None
  ) = None
  lead_diag_cont_cache: (
      dict[tuple[int, bool, bool], tuple[int, str | None] | None] | None
  ) = None
  lead_edq_memo = cookie_edq_memo if cookie_edq_memo is not None else {}
  lead_mid_seg_cache: CookieMidSegCache = (
      cookie_mid_seg_cache if cookie_mid_seg_cache is not None else {}
  )
  if not is_quoted_key and is_cookie_key and ":" in conn_text:
    lead_cache = {}
    lead_ext_flag_cache = {}
    lead_cont_cache = {}
    lead_non_prose_cache = {}
    lead_scrubbed_cont_cache = {}
    lead_diag_cont_cache = {}
    key_tail_norm = _normalize_key_name(
        matched_key.rsplit(":", 1)[-1].rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    )
    is_set_cookie = key_tail_norm in (
        "set_cookie",
        "set_cookies",
    ) or key_tail_norm.endswith(("_set_cookie", "_set_cookies"))
    is_odd_esc_q = _starts_with_odd_escaped_quote(text, val_start)
    if next_char in ("{", "[", "(", '"', "'") or is_odd_esc_q:
      lead_line_ctx = _cookie_header_line_context(
          text, val_start, in_escaped_json=in_escaped_json
      )
      _, lead_unclosed_sq, lead_unclosed_dq = lead_line_ctx
    if next_char in ('"', "'") or is_odd_esc_q:
      lead_quoted_end = _scan_cookie_leading_quoted_end(
          text,
          val_start,
          is_set_cookie=is_set_cookie,
          in_escaped_json=in_escaped_json,
          has_unclosed_sq=lead_unclosed_sq,
          has_unclosed_dq=lead_unclosed_dq,
          cache=lead_cache,
          ext_flag_cache=lead_ext_flag_cache,
          cont_cache=lead_cont_cache,
          chain_cache=lead_chain_cache,
          _depth=_depth,
          _cookie_depth=_cookie_depth,
          non_prose_cache=lead_non_prose_cache,
          scrubbed_cont_cache=lead_scrubbed_cont_cache,
          diag_cont_cache=lead_diag_cont_cache,
          edq_memo=lead_edq_memo,
          mid_seg_cache=lead_mid_seg_cache,
          opaque_tok_cache=opaque_tok_cache,
          opaque_tok_end_cache=opaque_tok_end_cache,
      )
      is_cookie_quoted_lead = lead_quoted_end is not None
  enclosed_child_match: list[bool] = []
  if (
      (
          nl_count > 0
          or (is_same_line_quoted_child and not is_cookie_quoted_lead)
      )
      and not is_container
      and _is_sensitive_header_at(
          text,
          val_start,
          allow_mismatched_quote=True,
          is_quoted_parent=is_quoted_key,
          check_enclosing_quote=(
              is_quoted_key
              or next_char in ('"', "'")
              or _starts_with_odd_escaped_quote(text, val_start)
          ),
          enclosing_fail_from=enclosing_fail_from,
          out_enclosed_match=enclosed_child_match,
      )
  ):
    return None
  if (
      not is_quoted_key
      and nl_count == 0
      and val_start < n
      and next_char not in ("{", "[", "(", '"', "'", "\\")
      and not is_cookie_key
      and _PY_STR_PREFIX_RE.match(text, val_start) is None
      and _CTOR_PREFIX_RE.match(text, val_start) is None
  ):
    val_end = _scan_bare_value_end(text, val_start)
    if val_end <= val_start:
      return None
    raw_val = text[val_start:val_end].strip()
    if (
        (
            len(raw_val) <= 8
            and raw_val.isascii()
            and raw_val.isdigit()
            and _is_numeric_count_scalar(matched_key, raw_val)
        )
        or (
            len(raw_val) <= 5
            and raw_val.lower() in ("null", "true", "false", "none")
            and _is_safe_count_bool_or_null_scalar(matched_key, raw_val)
        )
        or (
            len(raw_val) <= 24
            and raw_val.lower() in _SAFE_AUTH_STATUS_VALUES
            and _is_safe_auth_status_scalar(matched_key, raw_val)
        )
    ):
      return val_end, None
    return val_end, "[REDACTED]"
  is_cookie_header = (
      not is_quoted_key
      and is_cookie_key
      and ":" in conn_text
      and (
          (
              next_char not in ("{", "[", "(", '"', "'")
              and not _starts_with_odd_escaped_quote(text, val_start)
          )
          or _scan_cookie_leading_container(
              text,
              val_start,
              is_set_cookie=is_set_cookie,
              in_escaped_json=in_escaped_json,
              has_unclosed_sq=lead_unclosed_sq,
              has_unclosed_dq=lead_unclosed_dq,
              cache=lead_cache,
              ext_flag_cache=lead_ext_flag_cache,
              cont_cache=lead_cont_cache,
              chain_cache=lead_chain_cache,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
              non_prose_cache=lead_non_prose_cache,
              scrubbed_cont_cache=lead_scrubbed_cont_cache,
              diag_cont_cache=lead_diag_cont_cache,
              edq_memo=lead_edq_memo,
              mid_seg_cache=lead_mid_seg_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
          )
          is not None
          or is_cookie_quoted_lead
      )
      and _PY_STR_PREFIX_RE.match(text, val_start) is None
      and _CTOR_PREFIX_RE.match(text, val_start) is None
  )
  if is_cookie_header:
    consumed = _consume_cookie_header_value(
        text,
        val_start,
        is_set_cookie=is_set_cookie,
        in_escaped_json=in_escaped_json,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
        edq_memo=lead_edq_memo,
        shared_mid_seg_cache=lead_mid_seg_cache,
        shared_chain_cache=lead_chain_cache,
        opaque_tok_cache=opaque_tok_cache,
        opaque_tok_end_cache=opaque_tok_end_cache,
        precomputed_lead_q_end=lead_quoted_end,
        shared_line_ctx=lead_line_ctx,
    )
  else:
    consumed = _consume_sensitive_kv_value(
        text, val_start, in_escaped_json=in_escaped_json
    )
  if consumed is None:
    return None
  val_end, replacement = consumed
  if (
      is_quoted_key
      and _is_json_colon_connector(conn_text)
      and replacement is not None
      and (nl_count > 0 or is_same_line_quoted_child)
      and not is_container
      and bool(enclosed_child_match)
      and _search_valid_critical_error_marker(text, val_start, val_end)
      is not None
  ):
    return None
  if (
      is_quoted_key
      and _is_json_colon_connector(conn_text)
      and val_end < n
      and replacement is not None
      and (
          in_json_object
          or (
              val_end > val_start
              and len(replacement) >= 2
              and replacement != "[REDACTED]"
              and not text[val_end].isspace()
              and text[val_end] not in ",;)}]"
              and (
                  "'" in text[val_start:val_end]
                  or '"' in text[val_start:val_end]
              )
          )
      )
  ):
    err_scan = val_end
    while err_scan < n and (
        text[err_scan] in (" ", "\t")
        or text[err_scan] in _NON_ASCII_UNICODE_HWS
    ):
      err_scan += 1
    starts_with_err_marker = (
        _CRITICAL_ERROR_MARKERS_RE.match(text, err_scan) is not None
    )
    is_child_delegatable = not starts_with_err_marker and bool(
        enclosed_child_match
    )
    json_probe_state: dict[str, int | bool] = {}
    json_end = _find_json_member_string_end(
        text,
        val_start,
        val_end,
        replacement,
        json_close_fail_from=json_close_fail_from,
        brace_index_cache=brace_index_cache,
        prose_memo=prose_memo,
        allow_comma_obj_fallback=not is_child_delegatable,
        out_state=json_probe_state,
    )
    if json_end is not None:
      val_end = json_end
    elif is_child_delegatable and json_probe_state.get("extension_attempted"):
      cf = json_probe_state.get("comma_fallback")
      if isinstance(cf, int) and not isinstance(cf, bool):
        lead_bs = 0
        while val_start + lead_bs < n and text[val_start + lead_bs] == "\\":
          lead_bs += 1
        mm = _try_mismatched_kv_redaction(
            text,
            val_start,
            val_start + lead_bs + 1,
            decode_escaped=(lead_bs > 0),
            enclosing_fail_from=enclosing_fail_from,
            json_close_fail_from=json_close_fail_from,
            brace_index_cache=brace_index_cache,
            prose_memo=prose_memo,
            cookie_edq_memo=cookie_edq_memo,
            cookie_mid_seg_cache=cookie_mid_seg_cache,
            cookie_chain_cache=cookie_chain_cache,
            opaque_tok_cache=opaque_tok_cache,
            opaque_tok_end_cache=opaque_tok_end_cache,
            in_escaped_json=in_escaped_json,
            _depth=_depth,
            _cookie_depth=_cookie_depth,
        )
        if mm is not None and mm[1] <= cf and not text[mm[1] : cf].strip():
          return None
        val_end = cf
      else:
        return None
  raw_val = ""
  if not is_container:
    raw_val = text[val_start:val_end].strip()
    unquoted_val = _strip_matching_quotes(raw_val)
    if (
        _is_numeric_count_scalar(matched_key, unquoted_val)
        or _is_safe_auth_status_scalar(matched_key, unquoted_val)
        or (
            raw_val == unquoted_val
            and _is_safe_count_bool_or_null_scalar(matched_key, raw_val)
        )
    ):
      return val_end, None
  if (
      is_quoted_key
      and _is_json_colon_connector(conn_text)
      and in_json_object
      and replacement == "[REDACTED]"
      and (
          (
              not is_container
              and (
                  raw_val in ("true", "false", "null")
                  or _JSON_NUMBER_RE.fullmatch(raw_val) is not None
              )
          )
          or (is_container and next_char in ("{", "[") and val_end < n)
      )
  ):
    delim = "\\" * key_lead_bs + '"'
    return val_end, f"{delim}[REDACTED]{delim}"
  return val_end, replacement


def _try_mismatched_kv_redaction(
    text: str,
    quote_start: int,
    inner_start: int,
    *,
    decode_escaped: bool,
    enclosing_fail_from: dict[tuple[bool, int, str], int] | None = None,
    json_close_fail_from: dict[tuple[bool, int, str, int], int] | None = None,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
    prose_memo: dict[tuple[bool, int, str], dict[int, bool]] | None = None,
    cookie_edq_memo: CookieEdqMemo | None = None,
    cookie_mid_seg_cache: CookieMidSegCache | None = None,
    cookie_chain_cache: CookieChainCache | None = None,
    opaque_tok_cache: dict[str, bool] | None = None,
    opaque_tok_end_cache: dict[tuple[int, bool], int | None] | None = None,
    in_escaped_json: bool = False,
    _depth: int = 0,
    _cookie_depth: int = 0,
) -> tuple[int, int, str | None] | None:
  """Attempts bounded KV redaction when a key's opening/closing quotes mismatch."""
  found = _scan_mismatched_quote_key_kv(text, inner_start)
  if found is None:
    return None
  _, close_start, conn_m = found
  raw_inner = text[inner_start:close_start]
  decoded_key = (
      _decode_escaped_quoted_kv_key(raw_inner)
      if decode_escaped
      else _decode_quoted_kv_key(f'"{raw_inner}"')
  )
  val_start, nl_count = _skip_kv_whitespace(text, conn_m.end())
  is_container = val_start < len(text) and text[val_start] in ("{", "[", "(")
  if not is_sensitive_key(decoded_key, is_container=is_container):
    return None
  in_json_object = _is_in_json_object_before(text, quote_start)
  redacted = _try_redact_sensitive_kv(
      text,
      decoded_key,
      conn_m.group(0),
      val_start,
      nl_count,
      is_quoted_key=True,
      in_json_object=in_json_object,
      enclosing_fail_from=enclosing_fail_from,
      json_close_fail_from=json_close_fail_from,
      brace_index_cache=brace_index_cache,
      prose_memo=prose_memo,
      cookie_edq_memo=cookie_edq_memo,
      cookie_mid_seg_cache=cookie_mid_seg_cache,
      cookie_chain_cache=cookie_chain_cache,
      opaque_tok_cache=opaque_tok_cache,
      opaque_tok_end_cache=opaque_tok_end_cache,
      in_escaped_json=in_escaped_json,
      _depth=_depth,
      _cookie_depth=_cookie_depth,
  )
  if redacted is None:
    return None
  val_end, replacement = redacted
  return val_start, val_end, replacement


def _scrub_multiline_nonsensitive_json_value(
    text: str,
    conn_end: int,
    quote_char: str,
    *,
    is_escaped: bool,
    lead_bs: int = 0,
    depth: int = 0,
    fallback_hops: int = 0,
    brace_index_cache: (
        dict[tuple[bool, int], tuple[list[int], dict[int, int]]] | None
    ) = None,
    allow_nested_decode: bool = True,
    in_escaped_json: bool = False,
    _cookie_depth: int = 0,
) -> tuple[int, int, str, bool] | None:
  """Scrubs a multiline nonsensitive JSON string value if well-formed."""
  if depth >= 3:
    return None
  n = len(text)
  ml_val_start = conn_end
  while ml_val_start < n and text[ml_val_start] in (" ", "\t", "\r", "\n"):
    ml_val_start += 1
  if ml_val_start >= n:
    return None

  if is_escaped:
    low_zero = (lead_bs + 1) & -(lead_bs + 1)
    expected_bs = low_zero - 1
    if expected_bs <= 0:
      return None
    val_bs = 0
    while ml_val_start + val_bs < n and text[ml_val_start + val_bs] == "\\":
      val_bs += 1
    if (
        val_bs != expected_bs
        or ml_val_start + val_bs >= n
        or text[ml_val_start + val_bs] != quote_char
    ):
      return None
    if (
        _scan_same_line_escaped_dq_end(
            text, ml_val_start + val_bs - 1, lead_bs=val_bs
        )[0]
        is not None
    ):
      return None
    ml_inner_start = ml_val_start + val_bs + 1
    period = low_zero * 2
    close_mod = val_bs % period
    ml_end: int | None = None
    ml_inner_end = -1
    q = ml_inner_start
    while q < n:
      q = text.find(quote_char, q)
      if q == -1:
        break
      bs = 0
      p = q - 1
      while p >= ml_inner_start and text[p] == "\\":
        bs += 1
        p -= 1
      if bs % period == close_mod:
        ml_end = q + 1
        ml_inner_end = q - val_bs
        break
      if ((bs + 1) & -(bs + 1)) < low_zero:
        break
      q += 1
    ml_nl_bs = max(1, low_zero // 2)
    if ml_end is None or not _is_valid_json_member_end(
        text,
        ml_end,
        is_escaped=True,
        lead_bs=val_bs,
        nl_bs=ml_nl_bs,
        brace_index_cache=brace_index_cache,
    ):
      return None
  else:
    ml_nl_bs = 1
    if (
        text[ml_val_start] != quote_char
        or _scan_same_line_quote_end(
            text, ml_val_start, in_escaped_json=in_escaped_json
        )
        is not None
    ):
      return None
    ml_end = _scan_quoted_value(
        text, ml_val_start, in_escaped_json=in_escaped_json
    )
    if ml_end is None or not _is_valid_json_member_end(
        text,
        ml_end,
        is_escaped=False,
        brace_index_cache=brace_index_cache,
    ):
      return None
    ml_inner_start = ml_val_start + 1
    ml_inner_end = ml_end - 1

  ml_pos = ml_inner_start
  while ml_pos < ml_inner_end:
    nl_p = text.find("\n", ml_pos, ml_inner_end)
    cr_p = text.find("\r", ml_pos, ml_inner_end)
    if nl_p == -1 and cr_p == -1:
      break
    if nl_p != -1 and (cr_p == -1 or nl_p < cr_p):
      ls = nl_p + 1
    elif cr_p + 1 < ml_inner_end and text[cr_p + 1] == "\n":
      ls = cr_p + 2
    else:
      ls = cr_p + 1
    while ls < ml_inner_end and text[ls] in (" ", "\t"):
      ls += 1
    if ls < ml_inner_end and _is_json_multiline_str_boundary(
        text, ls, is_escaped=is_escaped, nl_bs=ml_nl_bs
    ):
      return None
    ml_pos = ls

  inner_val = text[ml_inner_start:ml_inner_end]
  scrubbed_val = _scrub_quoted_inner(
      inner_val,
      quote_kind='\\"' if is_escaped else quote_char,
      depth=depth,
      lead_bs=val_bs if is_escaped else 1,
      fallback_hops=fallback_hops,
      allow_nested_decode=allow_nested_decode,
      in_escaped_json=in_escaped_json,
      _cookie_depth=_cookie_depth,
  )
  replacement = (
      text[ml_val_start:ml_inner_start]
      + scrubbed_val
      + text[ml_inner_end:ml_end]
  )
  return ml_val_start, ml_end, replacement, scrubbed_val != inner_val


def _scrub_sensitive_kv_in_text(
    text: str,
    *,
    _depth: int = 0,
    fallback_hops: int = 0,
    scrubbed_json_spans: Sequence[tuple[int, int]] = (),
    allow_nested_decode: bool = True,
    in_escaped_json: bool = False,
    _cookie_depth: int = 0,
    protected_char: str = "",
) -> str:
  """Redacts sensitive key=value / key: value / key is value pairs in O(N)."""
  token = _QUOTE_KV_FAIL_UNTIL.set({})
  obj_cache_token = _JSON_OBJ_CLOSE_CACHE.set({})
  cont_token = _ENCLOSING_CONT_MEMO.set({})
  hdr_token = _UNQUOTED_SENS_HDR_CACHE.set({})
  try:
    scrubbed = _scrub_sensitive_kv_in_text_impl(
        text,
        _depth=_depth,
        fallback_hops=fallback_hops,
        scrubbed_json_spans=scrubbed_json_spans,
        allow_nested_decode=allow_nested_decode,
        in_escaped_json=in_escaped_json,
        _cookie_depth=_cookie_depth,
    )
    if (
        protected_char
        and scrubbed.count(protected_char) != text.count(protected_char)
        and _surrogate_pair_precedes_sensitive_kv(text, protected_char)
    ):
      return "[REDACTED]"
    return scrubbed
  finally:
    _UNQUOTED_SENS_HDR_CACHE.reset(hdr_token)
    _ENCLOSING_CONT_MEMO.reset(cont_token)
    _JSON_OBJ_CLOSE_CACHE.reset(obj_cache_token)
    _QUOTE_KV_FAIL_UNTIL.reset(token)


def _scrub_sensitive_kv_in_text_impl(
    text: str,
    *,
    _depth: int = 0,
    fallback_hops: int = 0,
    scrubbed_json_spans: Sequence[tuple[int, int]] = (),
    allow_nested_decode: bool = True,
    in_escaped_json: bool = False,
    _cookie_depth: int = 0,
) -> str:
  """Redacts sensitive key=value / key: value / key is value pairs in O(N)."""
  out: list[str] = []
  emit_idx = 0
  scan_idx = 0
  n = len(text)
  num_spans = len(scrubbed_json_spans)
  span_idx = 0
  unclosed_edq_until: dict[int, int] = {}
  enclosing_fail_from: dict[tuple[bool, int, str], int] = {}
  json_close_fail_from: dict[tuple[bool, int, str, int], int] = {}
  brace_index_cache: dict[
      tuple[bool, int], tuple[list[int], dict[int, int]]
  ] = {}
  prose_memo: dict[tuple[bool, int, str], dict[int, bool]] = {}
  cookie_edq_memo: CookieEdqMemo = {}
  cookie_mid_seg_cache: CookieMidSegCache = {}
  cookie_chain_cache: CookieChainCache = {}
  opaque_tok_cache: dict[str, bool] = {}
  opaque_tok_end_cache: dict[tuple[int, bool], int | None] = {}
  while scan_idx < n:
    match = _KV_SCAN_NEXT_RE.search(text, scan_idx)
    if match is None:
      break
    start = match.start()
    while span_idx < num_spans and scrubbed_json_spans[span_idx][1] <= start:
      span_idx += 1
    in_scrubbed_span = (
        span_idx < num_spans and scrubbed_json_spans[span_idx][0] <= start
    )

    if match.group("bare") is None:
      # Branch A: escaped single quote or JSON \t/\r/\n escape sequence.
      if text[start : start + 2] in ("\\'", "\\t", "\\r", "\\n"):
        lead_bs = _count_backslashes_ending_at(text, start)
        if lead_bs % 2 == 0:
          scan_idx = start + 1
        else:
          if text[start + 1] == "'":
            mismatched = _try_mismatched_kv_redaction(
                text,
                start - lead_bs + 1,
                start + 2,
                decode_escaped=True,
                enclosing_fail_from=enclosing_fail_from,
                json_close_fail_from=json_close_fail_from,
                brace_index_cache=brace_index_cache,
                prose_memo=prose_memo,
                cookie_edq_memo=cookie_edq_memo,
                cookie_mid_seg_cache=cookie_mid_seg_cache,
                cookie_chain_cache=cookie_chain_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            if mismatched is not None:
              val_start, val_end, replacement = mismatched
              if replacement is not None:
                out.append(text[emit_idx:val_start])
                out.append(replacement)
                emit_idx = val_end
              scan_idx = val_end
              continue
          scan_idx = start + 2
        continue

      # Branch B: escaped double-quoted token \"...\".
      if text[start : start + 2] == '\\"':
        lead_bs = _count_backslashes_ending_at(text, start)
        if lead_bs % 2 == 0:
          scan_idx = start + 1
          continue
        close_mod, _, _ = _escaped_quote_mod_and_period(lead_bs)
        if start < unclosed_edq_until.get(close_mod, 0):
          end_tok = None
          stop_pos = start + 2
          close_start = start + 2
        else:
          end_tok, stop_pos, close_start = _scan_same_line_escaped_dq_end(
              text, start, lead_bs=lead_bs
          )
          if end_tok is None and stop_pos > unclosed_edq_until.get(
              close_mod, 0
          ):
            unclosed_edq_until[close_mod] = stop_pos
        if end_tok is None:
          if stop_pos < n and text[stop_pos] == '"' and close_start > start + 2:
            mismatched_end = stop_pos + 1
            conn_m = _QUOTED_CONN_RE.match(text, mismatched_end)
            if conn_m is not None:
              (
                  decoded_key,
                  emitted_key,
                  val_start,
                  nl_count,
                  is_sensitive_outer,
                  in_json_object,
              ) = _inspect_quoted_kv_token(
                  text,
                  start,
                  mismatched_end,
                  conn_m,
                  quote_kind='\\"',
                  depth=_depth,
                  close_start=close_start,
                  lead_bs=lead_bs,
                  skip_inner_scrub=in_scrubbed_span,
                  fallback_hops=fallback_hops,
                  allow_nested_decode=allow_nested_decode,
                  in_escaped_json=in_escaped_json,
                  _cookie_depth=_cookie_depth,
              )
              key_changed = emitted_key != text[start:mismatched_end]
              if is_sensitive_outer:
                redacted = _try_redact_sensitive_kv(
                    text,
                    decoded_key,
                    conn_m.group(0),
                    val_start,
                    nl_count,
                    is_quoted_key=True,
                    in_json_object=in_json_object,
                    enclosing_fail_from=enclosing_fail_from,
                    json_close_fail_from=json_close_fail_from,
                    brace_index_cache=brace_index_cache,
                    prose_memo=prose_memo,
                    cookie_edq_memo=cookie_edq_memo,
                    cookie_mid_seg_cache=cookie_mid_seg_cache,
                    cookie_chain_cache=cookie_chain_cache,
                    opaque_tok_cache=opaque_tok_cache,
                    opaque_tok_end_cache=opaque_tok_end_cache,
                    in_escaped_json=in_escaped_json,
                    _depth=_depth,
                    _cookie_depth=_cookie_depth,
                )
                if redacted is None:
                  if key_changed:
                    out.append(
                        text[emit_idx:start]
                        + emitted_key
                        + text[mismatched_end : conn_m.end()]
                    )
                    emit_idx = conn_m.end()
                  scan_idx = conn_m.end()
                else:
                  val_end, replacement = redacted
                  if replacement is None:
                    if key_changed:
                      out.append(
                          text[emit_idx:start]
                          + emitted_key
                          + text[mismatched_end:val_end]
                      )
                      emit_idx = val_end
                  else:
                    if key_changed:
                      out.append(
                          text[emit_idx:start]
                          + emitted_key
                          + text[mismatched_end:val_start]
                      )
                    else:
                      out.append(text[emit_idx:val_start])
                    out.append(replacement)
                    emit_idx = val_end
                  scan_idx = val_end
                continue
              raw_mismatch_inner = text[start + 2 : close_start]
              if (
                  raw_mismatch_inner
                  and not raw_mismatch_inner[0].isspace()
                  and ";" not in raw_mismatch_inner
              ):
                if key_changed:
                  out.append(
                      text[emit_idx:start]
                      + emitted_key
                      + text[mismatched_end : conn_m.end()]
                  )
                  emit_idx = conn_m.end()
                scan_idx = conn_m.end()
                continue
          mismatched = _try_mismatched_kv_redaction(
              text,
              start - lead_bs + 1,
              start + 2,
              decode_escaped=True,
              enclosing_fail_from=enclosing_fail_from,
              json_close_fail_from=json_close_fail_from,
              brace_index_cache=brace_index_cache,
              prose_memo=prose_memo,
              cookie_edq_memo=cookie_edq_memo,
              cookie_mid_seg_cache=cookie_mid_seg_cache,
              cookie_chain_cache=cookie_chain_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          if mismatched is not None:
            val_start, val_end, replacement = mismatched
            if replacement is not None:
              out.append(text[emit_idx:val_start])
              out.append(replacement)
              emit_idx = val_end
            scan_idx = val_end
            continue
          scan_idx = start + 2
          continue
        raw_inner = text[start + 2 : close_start]
        closing_delim = text[close_start:end_tok]
        conn_m = _QUOTED_CONN_RE.match(text, end_tok)
        if conn_m is not None:
          (
              decoded_key,
              emitted_key,
              val_start,
              nl_count,
              is_sensitive_outer,
              in_json_object,
          ) = _inspect_quoted_kv_token(
              text,
              start,
              end_tok,
              conn_m,
              quote_kind='\\"',
              depth=_depth,
              close_start=close_start,
              lead_bs=lead_bs,
              skip_inner_scrub=in_scrubbed_span,
              fallback_hops=fallback_hops,
              allow_nested_decode=allow_nested_decode,
              in_escaped_json=in_escaped_json,
              _cookie_depth=_cookie_depth,
          )
          key_changed = emitted_key != text[start:end_tok]
          if is_sensitive_outer:
            redacted = _try_redact_sensitive_kv(
                text,
                decoded_key,
                conn_m.group(0),
                val_start,
                nl_count,
                is_quoted_key=True,
                in_json_object=in_json_object,
                key_lead_bs=lead_bs,
                enclosing_fail_from=enclosing_fail_from,
                json_close_fail_from=json_close_fail_from,
                brace_index_cache=brace_index_cache,
                prose_memo=prose_memo,
                cookie_edq_memo=cookie_edq_memo,
                cookie_mid_seg_cache=cookie_mid_seg_cache,
                cookie_chain_cache=cookie_chain_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            if redacted is None:
              if key_changed:
                out.append(
                    text[emit_idx:start]
                    + emitted_key
                    + text[end_tok : conn_m.end()]
                )
                emit_idx = conn_m.end()
              scan_idx = conn_m.end()
            else:
              val_end, replacement = redacted
              if replacement is None:
                if key_changed:
                  out.append(
                      text[emit_idx:start] + emitted_key + text[end_tok:val_end]
                  )
                  emit_idx = val_end
              else:
                if key_changed:
                  out.append(
                      text[emit_idx:start]
                      + emitted_key
                      + text[end_tok:val_start]
                  )
                else:
                  out.append(text[emit_idx:val_start])
                out.append(replacement)
                emit_idx = val_end
              scan_idx = val_end
            continue
          if (
              not in_scrubbed_span
              and not is_sensitive_outer
              and _is_json_colon_connector(conn_m.group(0))
          ):
            ml_res = _scrub_multiline_nonsensitive_json_value(
                text,
                conn_m.end(),
                '"',
                is_escaped=True,
                lead_bs=lead_bs,
                depth=_depth,
                fallback_hops=fallback_hops,
                brace_index_cache=brace_index_cache,
                allow_nested_decode=allow_nested_decode,
                in_escaped_json=in_escaped_json,
                _cookie_depth=_cookie_depth,
            )
            if ml_res is not None:
              ml_val_start, ml_end, ml_repl, ml_changed = ml_res
              if key_changed or ml_changed:
                prefix = (
                    text[emit_idx:start]
                    + emitted_key
                    + text[end_tok:ml_val_start]
                    if key_changed
                    else text[emit_idx:ml_val_start]
                )
                out.append(prefix + ml_repl)
                emit_idx = ml_end
              scan_idx = ml_end
              continue
          if key_changed:
            out.append(
                text[emit_idx:start]
                + emitted_key
                + text[end_tok : conn_m.end()]
            )
            emit_idx = conn_m.end()
          scan_idx = conn_m.end()
          continue
        if not in_scrubbed_span and ("\\" in raw_inner or "'" in raw_inner):
          mismatched = _try_mismatched_kv_redaction(
              text,
              start - lead_bs + 1,
              start + 2,
              decode_escaped=True,
              enclosing_fail_from=enclosing_fail_from,
              json_close_fail_from=json_close_fail_from,
              brace_index_cache=brace_index_cache,
              prose_memo=prose_memo,
              cookie_edq_memo=cookie_edq_memo,
              cookie_mid_seg_cache=cookie_mid_seg_cache,
              cookie_chain_cache=cookie_chain_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          if mismatched is not None:
            val_start, val_end, replacement = mismatched
            outer_close_start = close_start
            outer_is_balanced_close = (
                val_start < outer_close_start
                and (end_tok >= n or text[end_tok] in " \t\r\n,;)}]")
                and not _quote_opens_kv_at(
                    text, end_tok - 2, escaped_dq=True, allow_semicolon_key=True
                )
            )
            if outer_is_balanced_close:
              val_end = min(val_end, outer_close_start)
              if replacement is not None:
                out.append(text[emit_idx:val_start])
                out.append(replacement)
                if val_end < outer_close_start:
                  tail = text[val_end:outer_close_start]
                  out.append(
                      _scrub_quoted_inner(
                          tail,
                          quote_kind='\\"',
                          depth=_depth,
                          lead_bs=lead_bs,
                          fallback_hops=fallback_hops,
                          allow_nested_decode=allow_nested_decode,
                          in_escaped_json=in_escaped_json,
                          _cookie_depth=_cookie_depth,
                      )
                  )
                out.append(text[outer_close_start:end_tok])
                emit_idx = end_tok
              elif val_end < outer_close_start:
                tail = text[val_end:outer_close_start]
                scrubbed_tail = _scrub_quoted_inner(
                    tail,
                    quote_kind='\\"',
                    depth=_depth,
                    lead_bs=lead_bs,
                    fallback_hops=fallback_hops,
                    allow_nested_decode=allow_nested_decode,
                    in_escaped_json=in_escaped_json,
                    _cookie_depth=_cookie_depth,
                )
                if scrubbed_tail != tail:
                  out.append(text[emit_idx:val_end])
                  out.append(scrubbed_tail)
                  out.append(text[outer_close_start:end_tok])
                  emit_idx = end_tok
              scan_idx = end_tok
              continue
            if replacement is not None:
              out.append(text[emit_idx:val_start])
              out.append(replacement)
              emit_idx = val_end
            scan_idx = val_end
            continue
        if _quote_opens_kv_at(text, end_tok - 2, escaped_dq=True):
          scan_idx = start + 2
          continue
        if _inner_ends_with_kv_connector(raw_inner):
          after_ws = end_tok
          while after_ws < n and text[after_ws] in (" ", "\t"):
            after_ws += 1
          if (
              after_ws < n
              and text[after_ws] not in ',;)}]\r\n"'
              and not (
                  after_ws > end_tok
                  and _BARE_KV_RE.match(text, after_ws) is not None
              )
          ):
            scan_idx = start + 2
            continue
        if in_scrubbed_span:
          scan_idx = end_tok
          continue
        if span_idx < num_spans:
          c_start, c_end = scrubbed_json_spans[span_idx]
          if c_start <= start + 1 and end_tok - 1 <= c_end:
            scan_idx = end_tok
            continue
        scrubbed = _scrub_quoted_inner(
            raw_inner,
            quote_kind='\\"',
            depth=_depth,
            lead_bs=lead_bs,
            fallback_hops=fallback_hops,
            allow_nested_decode=allow_nested_decode,
            in_escaped_json=in_escaped_json,
            pem_truncated_at_raw_quote=(
                "-----BEGIN" in raw_inner
                and _raw_quote_lacks_json_termination(text, end_tok)
            ),
            _cookie_depth=_cookie_depth,
        )
        if scrubbed != raw_inner:
          out.append(text[emit_idx:start] + '\\"' + scrubbed + closing_delim)
          emit_idx = end_tok
        scan_idx = end_tok
        continue

      # Branch C: plain double- or single-quoted token "..." / '...'.
      if text[start] in ('"', "'"):
        ch = text[start]
        if ch == "'" and start > 0 and text[start - 1].isalnum():
          scan_idx = start + 1
          continue
        end_tok = _scan_same_line_quote_end(
            text, start, in_escaped_json=in_escaped_json
        )
        if end_tok is None:
          mismatched = _try_mismatched_kv_redaction(
              text,
              start,
              start + 1,
              decode_escaped=False,
              enclosing_fail_from=enclosing_fail_from,
              json_close_fail_from=json_close_fail_from,
              brace_index_cache=brace_index_cache,
              prose_memo=prose_memo,
              cookie_edq_memo=cookie_edq_memo,
              cookie_mid_seg_cache=cookie_mid_seg_cache,
              cookie_chain_cache=cookie_chain_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          if mismatched is not None:
            val_start, val_end, replacement = mismatched
            if replacement is not None:
              out.append(text[emit_idx:val_start])
              out.append(replacement)
              emit_idx = val_end
            scan_idx = val_end
            continue
          scan_idx = start + 1
          continue
        raw_inner = text[start + 1 : end_tok - 1]
        conn_m = _QUOTED_CONN_RE.match(text, end_tok)
        if conn_m is not None:
          (
              decoded_key,
              emitted_key,
              val_start,
              nl_count,
              is_sensitive_outer,
              in_json_object,
          ) = _inspect_quoted_kv_token(
              text,
              start,
              end_tok,
              conn_m,
              quote_kind=ch,
              depth=_depth,
              skip_inner_scrub=in_scrubbed_span,
              fallback_hops=fallback_hops,
              allow_nested_decode=allow_nested_decode,
              in_escaped_json=in_escaped_json,
              _cookie_depth=_cookie_depth,
          )
          key_changed = emitted_key != text[start:end_tok]
          if is_sensitive_outer:
            redacted = _try_redact_sensitive_kv(
                text,
                decoded_key,
                conn_m.group(0),
                val_start,
                nl_count,
                is_quoted_key=True,
                in_json_object=in_json_object,
                enclosing_fail_from=enclosing_fail_from,
                json_close_fail_from=json_close_fail_from,
                brace_index_cache=brace_index_cache,
                prose_memo=prose_memo,
                cookie_edq_memo=cookie_edq_memo,
                cookie_mid_seg_cache=cookie_mid_seg_cache,
                cookie_chain_cache=cookie_chain_cache,
                opaque_tok_cache=opaque_tok_cache,
                opaque_tok_end_cache=opaque_tok_end_cache,
                in_escaped_json=in_escaped_json,
                _depth=_depth,
                _cookie_depth=_cookie_depth,
            )
            if redacted is None:
              if key_changed:
                out.append(
                    text[emit_idx:start]
                    + emitted_key
                    + text[end_tok : conn_m.end()]
                )
                emit_idx = conn_m.end()
              scan_idx = conn_m.end()
            else:
              val_end, replacement = redacted
              if replacement is None:
                if key_changed:
                  out.append(
                      text[emit_idx:start] + emitted_key + text[end_tok:val_end]
                  )
                  emit_idx = val_end
              else:
                if key_changed:
                  out.append(
                      text[emit_idx:start]
                      + emitted_key
                      + text[end_tok:val_start]
                  )
                else:
                  out.append(text[emit_idx:val_start])
                out.append(replacement)
                emit_idx = val_end
              scan_idx = val_end
            continue
          if (
              not in_scrubbed_span
              and not is_sensitive_outer
              and _is_json_colon_connector(conn_m.group(0))
          ):
            ml_res = _scrub_multiline_nonsensitive_json_value(
                text,
                conn_m.end(),
                ch,
                is_escaped=False,
                depth=_depth,
                fallback_hops=fallback_hops,
                brace_index_cache=brace_index_cache,
                allow_nested_decode=allow_nested_decode,
                in_escaped_json=in_escaped_json,
                _cookie_depth=_cookie_depth,
            )
            if ml_res is not None:
              ml_val_start, ml_end, ml_repl, ml_changed = ml_res
              if key_changed or ml_changed:
                prefix = (
                    text[emit_idx:start]
                    + emitted_key
                    + text[end_tok:ml_val_start]
                    if key_changed
                    else text[emit_idx:ml_val_start]
                )
                out.append(prefix + ml_repl)
                emit_idx = ml_end
              scan_idx = ml_end
              continue
          if key_changed:
            out.append(
                text[emit_idx:start]
                + emitted_key
                + text[end_tok : conn_m.end()]
            )
            emit_idx = conn_m.end()
          scan_idx = conn_m.end()
          continue
        if not in_scrubbed_span and (
            "\\" in raw_inner or ("'" if ch == '"' else '"') in raw_inner
        ):
          mismatched = _try_mismatched_kv_redaction(
              text,
              start,
              start + 1,
              decode_escaped=(ch == '"'),
              enclosing_fail_from=enclosing_fail_from,
              json_close_fail_from=json_close_fail_from,
              brace_index_cache=brace_index_cache,
              prose_memo=prose_memo,
              cookie_edq_memo=cookie_edq_memo,
              cookie_mid_seg_cache=cookie_mid_seg_cache,
              cookie_chain_cache=cookie_chain_cache,
              opaque_tok_cache=opaque_tok_cache,
              opaque_tok_end_cache=opaque_tok_end_cache,
              in_escaped_json=in_escaped_json,
              _depth=_depth,
              _cookie_depth=_cookie_depth,
          )
          if mismatched is not None:
            val_start, val_end, replacement = mismatched
            outer_close_start = end_tok - 1
            outer_is_balanced_close = (
                val_start < outer_close_start
                and (end_tok >= n or text[end_tok] in " \t\r\n,;)}]")
                and not _quote_opens_kv_at(
                    text,
                    outer_close_start,
                    escaped_dq=False,
                    allow_semicolon_key=True,
                )
            )
            if outer_is_balanced_close:
              val_end = min(val_end, outer_close_start)
              if replacement is not None:
                out.append(text[emit_idx:val_start])
                out.append(replacement)
                if val_end < outer_close_start:
                  tail = text[val_end:outer_close_start]
                  out.append(
                      _scrub_quoted_inner(
                          tail,
                          quote_kind=ch,
                          depth=_depth,
                          fallback_hops=fallback_hops,
                          allow_nested_decode=allow_nested_decode,
                          in_escaped_json=in_escaped_json,
                          _cookie_depth=_cookie_depth,
                      )
                  )
                out.append(text[outer_close_start:end_tok])
                emit_idx = end_tok
              elif val_end < outer_close_start:
                tail = text[val_end:outer_close_start]
                scrubbed_tail = _scrub_quoted_inner(
                    tail,
                    quote_kind=ch,
                    depth=_depth,
                    fallback_hops=fallback_hops,
                    allow_nested_decode=allow_nested_decode,
                    in_escaped_json=in_escaped_json,
                    _cookie_depth=_cookie_depth,
                )
                if scrubbed_tail != tail:
                  out.append(text[emit_idx:val_end])
                  out.append(scrubbed_tail)
                  out.append(text[outer_close_start:end_tok])
                  emit_idx = end_tok
              scan_idx = end_tok
              continue
            if replacement is not None:
              out.append(text[emit_idx:val_start])
              out.append(replacement)
              emit_idx = val_end
            scan_idx = val_end
            continue
        if _quote_opens_kv_at(text, end_tok - 1, escaped_dq=False):
          scan_idx = start + 1
          continue
        if _inner_ends_with_kv_connector(raw_inner):
          after_ws = end_tok
          while after_ws < n and text[after_ws] in (" ", "\t"):
            after_ws += 1
          if (
              after_ws < n
              and text[after_ws] not in ",;)}]\r\n"
              and not (
                  after_ws > end_tok
                  and _BARE_KV_RE.match(text, after_ws) is not None
              )
          ):
            scan_idx = start + 1
            continue
        if in_scrubbed_span:
          scan_idx = end_tok
          continue
        if span_idx < num_spans:
          c_start, c_end = scrubbed_json_spans[span_idx]
          if c_start <= start + 1 and end_tok - 1 <= c_end:
            scan_idx = end_tok
            continue
        scrubbed = _scrub_quoted_inner(
            raw_inner,
            quote_kind=ch,
            depth=_depth,
            fallback_hops=fallback_hops,
            allow_nested_decode=allow_nested_decode,
            in_escaped_json=in_escaped_json,
            pem_truncated_at_raw_quote=(
                "-----BEGIN" in raw_inner
                and ch == '"'
                and _raw_quote_lacks_json_termination(text, end_tok)
            ),
            _cookie_depth=_cookie_depth,
        )
        if scrubbed != raw_inner:
          out.append(text[emit_idx:start] + ch + scrubbed + ch)
          emit_idx = end_tok
        scan_idx = end_tok
        continue

    # Branch D: bare or slash/colon-chained KV match.
    match_end = match.end()
    if (
        start >= 2
        and text[start - 2] == "\\"
        and text[start - 1] in ("t", "r", "n")
        and _count_backslashes_ending_at(text, start - 2) % 2 == 0
    ):
      scan_idx = match_end
      continue
    matched_key, conn_text, val_start, nl_count, match_end = (
        _resolve_bare_or_path_kv(text, match)
    )
    if matched_key is None:
      if match.group("conn") == ":" and (
          text.startswith("//", match_end)
          or text.startswith("\\/\\/", match_end)
      ):
        url_pos, auth_redact_span, stopped_at_kv_seg = (
            _scan_url_authority_and_safe_path(text, match_end)
        )
        if auth_redact_span is not None:
          pass_start, pass_end = auth_redact_span
          out.append(text[emit_idx:pass_start])
          out.append("[REDACTED]")
          emit_idx = pass_end
        if stopped_at_kv_seg:
          seg_m = _UNANCHORED_BARE_KV_RE.match(text, url_pos)
          if seg_m is not None:
            seg_key, seg_conn, seg_val_start, seg_nl_count, seg_match_end = (
                _resolve_bare_or_path_kv(text, seg_m)
            )
            if seg_key is not None:
              seg_redacted = _try_redact_sensitive_kv(
                  text,
                  seg_key,
                  seg_conn,
                  seg_val_start,
                  seg_nl_count,
                  is_quoted_key=False,
                  enclosing_fail_from=enclosing_fail_from,
                  cookie_edq_memo=cookie_edq_memo,
                  cookie_mid_seg_cache=cookie_mid_seg_cache,
                  cookie_chain_cache=cookie_chain_cache,
                  opaque_tok_cache=opaque_tok_cache,
                  opaque_tok_end_cache=opaque_tok_end_cache,
                  in_escaped_json=in_escaped_json,
                  _depth=_depth,
                  _cookie_depth=_cookie_depth,
              )
              if seg_redacted is not None:
                seg_val_end, seg_replacement = seg_redacted
                if seg_replacement is not None:
                  out.append(text[emit_idx:seg_val_start])
                  out.append(seg_replacement)
                  emit_idx = seg_val_end
                scan_idx = seg_val_end
                continue
            scan_idx = max(match_end, seg_match_end)
            continue
        scan_idx = max(match_end, url_pos)
      else:
        scan_idx = match_end
      continue
    redacted = _try_redact_sensitive_kv(
        text,
        matched_key,
        conn_text,
        val_start,
        nl_count,
        is_quoted_key=False,
        enclosing_fail_from=enclosing_fail_from,
        cookie_edq_memo=cookie_edq_memo,
        cookie_mid_seg_cache=cookie_mid_seg_cache,
        cookie_chain_cache=cookie_chain_cache,
        opaque_tok_cache=opaque_tok_cache,
        opaque_tok_end_cache=opaque_tok_end_cache,
        in_escaped_json=in_escaped_json,
        _depth=_depth,
        _cookie_depth=_cookie_depth,
    )
    if redacted is None:
      scan_idx = match_end
      continue
    val_end, replacement = redacted
    if replacement is not None:
      out.append(text[emit_idx:val_start])
      out.append(replacement)
      emit_idx = val_end
    scan_idx = val_end
  if not out:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


_PEM_RFC1421_HDR_RE = re.compile(
    r"^(?:Proc-Type|DEK-Info|Version|Comment)\s*:\s*\S",
    re.IGNORECASE,
)
_PEM_B64_LINE_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_PEM_B64_JSON_PLUS_RE = re.compile(r"\\u002b", re.IGNORECASE)
_PEM_B64_SAFE_WORDS = frozenset({"true", "false", "null", "none", "done"})
_PEM_TRUNCATED_END_EXCLUDED_RE = re.compile(
    r"\b(?:PUBLIC|CERTIFICATE|CERT|CSR|PKCS7|CMS|MESSAGE|LOG|TRACE|SECTION)\b"
)
_PEM_TRUNCATED_END_RE = re.compile(
    r"^-----END(?:-{0,4}| +(?![ -])[A-Z0-9]+(?: +[A-Z0-9]+){0,5} *-{0,4})$"
)
_PEM_SHORT_UPPER_SAFE_RE = re.compile(r"^(?:HTTP[1-5]\d{2}|SIG[A-Z0-9]{2,8})$")
_PEM_TINY_SAFE_TOKENS: frozenset[str] = frozenset(
    {
        "OK",
        "NO",
        "YES",
        "END",
        "EOF",
        "ERR",
        "ACK",
        "NAK",
        "RUN",
        "SET",
        "GET",
        "PUT",
        "DEL",
        "NEW",
        "OLD",
        "LOG",
        "DBG",
        "INF",
        "WRN",
        "CRT",
        "N/A",
        "EIO",
    }
)
_PEM_SHORT_UPPER_SAFE_TOKENS: frozenset[str] = frozenset(
    {
        # 4-7 char log severity / operational / status / errno tokens
        "INFO",
        "WARN",
        "FAIL",
        "PASS",
        "DONE",
        "CRIT",
        "STOP",
        "SKIP",
        "WAIT",
        "IDLE",
        "BUSY",
        "INIT",
        "PING",
        "PONG",
        "OPEN",
        "TRUE",
        "NULL",
        "NONE",
        "VOID",
        "TEST",
        "EPERM",
        "EINTR",
        "ENXIO",
        "E2BIG",
        "EBADF",
        "EPIPE",
        "EFBIG",
        "EROFS",
        "EPROTO",
        "EAGAIN",
        "EACCES",
        "EFAULT",
        "EEXIST",
        "ENODEV",
        "EISDIR",
        "EINVAL",
        "ENFILE",
        "EMFILE",
        "ENOTTY",
        "ENOSPC",
        "ESPIPE",
        "EMLINK",
        "ERANGE",
        "ENOSYS",
        "ENOMSG",
        "EILSEQ",
        "ESTALE",
        "EDQUOT",
        "ENOENT",
        "ENOMEM",
        "ERROR",
        "RETRY",
        "ABORT",
        "READY",
        "ALERT",
        "DEBUG",
        "TRACE",
        "FATAL",
        "PANIC",
        "EMERG",
        "CODES",
        "STATUS",
        "FAILED",
        "PASSED",
        "ERRORS",
        "NOTICE",
        "CLOSED",
        "ACTIVE",
        "LOCKED",
        "DENIED",
        "ONLINE",
        "ABORTED",
        "TIMEOUT",
        "SKIPPED",
        "PENDING",
        "RUNNING",
        "CRASHED",
        "UNKNOWN",
        "INVALID",
        "EXPIRED",
        "MISSING",
        "SUCCESS",
        "FAILURE",
        "BLOCKED",
        "GRANTED",
        "REVOKED",
        "HEALTHY",
        "OFFLINE",
        "WARNING",
        "EDEADLK",
        "ENOTDIR",
        "ELOOP",
        "EBADMSG",
        "EBUSY",
        "EXDEV",
        "ESRCH",
        "ECHILD",
        "ENOTBLK",
        "ETXTBSY",
        "EMSGSIZE",
        "ENOTSOCK",
        "ENOPROTO",
        "ENETDOWN",
        "ENETRESET",
        "ENOBUFS",
        "EISCONN",
        "EALREADY",
        "EHOSTDOWN",
        "ECANCELED",
        "ETIMEDOUT",
        "ENOTEMPTY",
        "EOVERFLOW",
        "SIGKILL",
        "SIGTERM",
        "SIGINT",
        "SIGSEGV",
        "SIGABRT",
        # 8-char operational / status / errno tokens
        "CONTINUE",
        "FINISHED",
        "COMPLETE",
        "RECEIVED",
        "SHUTDOWN",
        "ROLLBACK",
        "CONFLICT",
        "DEADLINE",
        "NOTFOUND",
        "NOTREADY",
        "TIMEOUTS",
        "DATALOSS",
        "INACTIVE",
        "UNLOCKED",
        "RETRYING",
        "STARTING",
        "STOPPING",
        "ACCEPTED",
        "DECLINED",
        "VERIFIED",
        "DISABLED",
        "TIMEDOUT",
        "CANCELED",
        "ABORTING",
        "ENOTCONN",
        "ENOTSUPP",
        "INTERNAL",
        "EXTERNAL",
        "CRITICAL",
        "WARNINGS",
        "FAILURES",
        "REJECTED",
        "APPROVED",
        "FALLBACK",
        "DEGRADED",
        "THROTTLE",
        "OVERLOAD",
        "RESPONSE",
        "REDIRECT",
        "UPSTREAM",
        "ENDPOINT",
        "DATABASE",
        "UPLOADED",
        "MODIFIED",
        "ARCHIVED",
        "REQUIRED",
        "OPTIONAL",
        "MISMATCH",
        "OVERFLOW",
        "PROTOCOL",
        "SECURITY",
        "RECOVERY",
        "RESOLVED",
        # 9-15 char operational / gRPC / errno tokens
        "EXCEPTION",
        "CANCELLED",
        "UNHEALTHY",
        "ECONNRESET",
        "ESHUTDOWN",
        "ENOTRECOV",
        "EOWNERDEAD",
        "EINPROGRESS",
        "ENETUNREACH",
        "EADDRINUSE",
        "EAFNOSUPPORT",
        "ECONNABORTED",
        "EHOSTUNREACH",
        "EWOULDBLOCK",
        "ENOPROTOOPT",
        "EPROTOTYPE",
        "ENAMETOOLONG",
        "EADDRNOTAVAIL",
        "EADV",
        "ECHRNG",
        "ECOMM",
        "EDEADLOCK",
        "EDESTADDRREQ",
        "EDOTDOT",
        "EIDRM",
        "EISNAM",
        "EKEYEXPIRED",
        "EKEYREJECTED",
        "EKEYREVOKED",
        "EL2HLT",
        "EL2NSYNC",
        "EL3HLT",
        "EL3RST",
        "ELIBACC",
        "ELIBBAD",
        "ELIBEXEC",
        "ELIBMAX",
        "ELIBSCN",
        "ELNRNG",
        "EMEDIUMTYPE",
        "EMULTIHOP",
        "ENAVAIL",
        "ENOANO",
        "ENOCSI",
        "ENODATA",
        "ENOEXEC",
        "ENOKEY",
        "ENOLCK",
        "ENOLINK",
        "ENOMEDIUM",
        "ENONET",
        "ENOPKG",
        "ENOSR",
        "ENOSTR",
        "ENOTRECOVERABLE",
        "ENOTSUP",
        "ENOTUNIQ",
        "EPFNOSUPPORT",
        "EPROTONOSUPPORT",
        "EREMCHG",
        "EREMOTE",
        "EREMOTEIO",
        "ERESTART",
        "ERFKILL",
        "ESOCKTNOSUPPORT",
        "ESTRPIPE",
        "ETIME",
        "ETOOMANYREFS",
        "EUCLEAN",
        "EUNATCH",
        "EUSERS",
        "EXFULL",
        "ECANCELLED",
        "UNAVAILABLE",
        "OUTOFRANGE",
        "ECONNREFUSED",
        "UNAUTHORIZED",
        "DISCONNECTED",
        "UNREGISTERED",
        "ACKNOWLEDGED",
        "INITIALIZING",
        "RECONNECTING",
        "INVALIDTOKEN",
        "ACCESSDENIED",
        "ALREADYEXISTS",
        "UNIMPLEMENTED",
        "UNAUTHENTICATED",
    }
)


def _is_pem_truncated_end_line(line: str) -> bool:
  """Returns True for a partial private-key ``-----END...`` footer line."""
  s = line.strip()
  if not s.startswith("-----END"):
    return False
  if _PEM_END_RE.fullmatch(s) is not None:
    return False
  if _PEM_TRUNCATED_END_RE.fullmatch(s) is None:
    return False
  return _PEM_TRUNCATED_END_EXCLUDED_RE.search(s) is None


def _is_pem_unpadded_short_token(s: str) -> bool:
  """Returns True for 1-3 char unpadded Base64 candidate tokens."""
  return len(s) < 4 and not (s.endswith("=") and len(s) >= 2)


def _is_pem_tiny_b64_tail_line(line: str, *, saw_body: bool) -> bool:
  """Returns True for a 1-3 char Base64 final tail inside an active PEM block."""
  if not saw_body:
    return False
  s = line.strip()
  if not s or len(s) > 3 or s.endswith("="):
    return False
  if s.upper() in _PEM_TINY_SAFE_TOKENS:
    return False
  return _PEM_B64_LINE_RE.fullmatch(s) is not None


def _is_pem_b64_safe_peek_candidate(line: str) -> bool:
  """Returns True if line is valid Base64 (>=4 chars) exempted as a safe token."""
  s = line.strip()
  if len(s) < 4:
    return False
  if _PEM_B64_LINE_RE.fullmatch(s) is None:
    return False
  return not _is_pem_truncated_cont_line(s)


def _is_strong_pem_body_or_end(line: str) -> bool:
  """Returns True for a strong Base64 PEM body line or full/partial END footer."""
  s = line.strip()
  if not s:
    return False
  if _PEM_END_RE.search(s) is not None or _is_pem_truncated_end_line(s):
    return True
  if not _is_pem_truncated_cont_line(s):
    return False
  return (
      len(s) >= 16
      or "=" in s
      or "+" in s
      or "/" in s
      or any("a" <= ch <= "z" for ch in s)
  )


def _is_pem_truncated_cont_line(line: str, *, saw_body: bool = False) -> bool:
  """Returns True if line looks like an RFC 1421 header or Base64 PEM body."""
  s = line.strip()
  if not s:
    return False
  if _PEM_RFC1421_HDR_RE.match(s) is not None:
    return True
  if s == "==":
    return True
  if _is_pem_unpadded_short_token(s):
    return _is_pem_tiny_b64_tail_line(s, saw_body=saw_body)
  if "\f" in s or "\x85" in s:
    fragments = re.split("[\f\x85]", s)
    if len(fragments) > 1 and all(
        fragment and _PEM_B64_LINE_RE.fullmatch(fragment) is not None
        for fragment in fragments
    ):
      s = "".join(fragments)
  if "\\" in s:
    s = _PEM_B64_JSON_PLUS_RE.sub("+", s.replace(r"\/", "/"))
  if _PEM_B64_LINE_RE.fullmatch(s) is None:
    return False
  if _CRITICAL_ERROR_MARKERS_RE.fullmatch(s) is not None:
    return False
  lowered = s.lower()
  if lowered in _SAFE_AUTH_STATUS_VALUES or lowered in _PEM_B64_SAFE_WORDS:
    return False
  if (
      len(s) < 16
      and "=" not in s
      and "+" not in s
      and "/" not in s
      and not any("a" <= ch <= "z" for ch in s)
  ):
    if (
        _PEM_SHORT_UPPER_SAFE_RE.fullmatch(s) is not None
        or s in _PEM_SHORT_UPPER_SAFE_TOKENS
    ):
      return False
  return True


def _next_non_empty_line_idx(lines: Sequence[str], idx: int) -> int | None:
  """Returns index of next non-empty line at/after ``idx``, else None."""
  j = idx
  n = len(lines)
  while j < n:
    if lines[j].strip():
      return j
    j += 1
  return None


def _is_pem_digit_tail_before_text(
    line: str,
    next_non_empty_line: str | None,
    *,
    escape_depth: int = 0,
) -> bool:
  """Returns True for a tiny digit status followed by real non-PEM text."""
  s = line.strip()
  if (
      not s.isascii()
      or not s.isdigit()
      or len(s) > 3
      or next_non_empty_line is None
  ):
    return False
  nxt = _bounded_decoded_pem_follower_line(
      next_non_empty_line, escape_depth=escape_depth
  )
  if nxt is None:
    return False
  return _is_strict_pem_diagnostic_follower(nxt)


def _pem_follower_has_cr_boundary(
    text: str | None, *, escape_depth: int = 0
) -> bool:
  """Returns True when a follower starts with CR after synthetic LF joins."""
  if text is None or escape_depth not in (0, 1, 2):
    return False
  lf_tokens = ("\n", r"\n", r"\\n")[: escape_depth + 1]
  offset = 0
  while True:
    for lf_token in reversed(lf_tokens):
      if text.startswith(lf_token, offset):
        offset += len(lf_token)
        break
    else:
      break
  return text.startswith(("\r", r"\r", r"\\r"), offset)


_MAX_PEM_FOLLOWER_LINE_CHARS = 4096
_JSON_SHORT_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_JSON_FOLLOWER_BOUNDARY_ESCAPE_RE = re.compile(
    r"(?<!\\)\\(?:f|u(?:000[a-dA-D]|001[c-eC-E]|0085|202[89]))"
)


def _decode_one_json_escape_level(text: str) -> str:
  """Decodes one level of JSON string escapes without parsing a container."""
  out: list[str] = []
  i = 0
  while i < len(text):
    if text[i] != "\\" or i + 1 >= len(text):
      out.append(text[i])
      i += 1
      continue
    marker = text[i + 1]
    if marker in _JSON_SHORT_ESCAPES:
      out.append(_JSON_SHORT_ESCAPES[marker])
      i += 2
      continue
    if marker == "u" and i + 6 <= len(text):
      hex_chars = text[i + 2 : i + 6]
      if re.fullmatch(r"[0-9a-fA-F]{4}", hex_chars) is None:
        out.append("\\")
        i += 1
        continue
      codepoint = int(hex_chars, 16)
      if (
          0xD800 <= codepoint <= 0xDBFF
          and i + 12 <= len(text)
          and text[i + 6 : i + 8] == "\\u"
      ):
        low_hex = text[i + 8 : i + 12]
        if re.fullmatch(r"[0-9a-fA-F]{4}", low_hex) is not None:
          low = int(low_hex, 16)
          if 0xDC00 <= low <= 0xDFFF:
            out.append(
                chr(0x10000 + ((codepoint - 0xD800) << 10) + low - 0xDC00)
            )
            i += 12
            continue
      out.append(chr(codepoint))
      i += 6
      continue
    out.append("\\")
    i += 1
  return "".join(out)


def _bounded_decoded_pem_follower_line(
    text: str, *, escape_depth: int
) -> str | None:
  """Returns the same bounded first non-empty follower line on every path."""
  if escape_depth not in (0, 1, 2):
    return None
  raw_chars_per_codepoint = (1, 12, 14)[escape_depth]
  raw_limit = (_MAX_PEM_FOLLOWER_LINE_CHARS + 2) * raw_chars_per_codepoint
  decoded = text[:raw_limit]
  for _ in range(escape_depth):
    if _JSON_FOLLOWER_BOUNDARY_ESCAPE_RE.search(decoded) is not None:
      return None
    decoded = _decode_one_json_escape_level(decoded)
  pos = 0
  limit = min(len(decoded), _MAX_PEM_FOLLOWER_LINE_CHARS + 1)
  while pos < limit:
    end = pos
    while end < limit and decoded[end] not in _BOUNDARY_LINE_BREAKS:
      end += 1
    if end < limit and decoded[end] not in "\r\n":
      return None
    if end > _MAX_PEM_FOLLOWER_LINE_CHARS:
      return None
    if (
        end == _MAX_PEM_FOLLOWER_LINE_CHARS
        and end < len(decoded)
        and decoded[end] not in "\r\n"
    ):
      return None
    if end == limit and limit < len(decoded):
      return None
    line = decoded[pos:end]
    if not line or not line.strip(" "):
      pos = end + 1
      continue
    if line.isspace():
      return None
    return line
  return None


_PEM_DIAGNOSTIC_WORD = r"(?:[a-z]{2,20}|[A-Z][a-z]{1,19}|[A-Z]{2,20})"
_PEM_DIAGNOSTIC_TEXT_RE = re.compile(
    rf"^{_PEM_DIAGNOSTIC_WORD}(?: |:)(?P<tail>[^\r\n]+)$"
)
_PEM_BRACKETED_DIAGNOSTIC_RE = re.compile(
    r"^\[[A-Za-z0-9 /:.\-]+\] (?P<body>[^\r\n]+)$"
)
_PEM_DIAGNOSTIC_WORD_RE = re.compile(rf"^{_PEM_DIAGNOSTIC_WORD}$")
_PEM_DIAGNOSTIC_FORBIDDEN_RE = re.compile(
    r"-----|PRIVATE KEY|\b(?:DEK-Info|Proc-Type)\b|\bDEK\s*:|"
    r"\b(?:Authorization|Bearer|Basic|Credentials?|Token|Password|Secret|"
    r"Passphrase|Cookies?|Set-Cookie|Api-Key|X-Api-Key)\b|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|;",
    re.IGNORECASE,
)
_PEM_DIAGNOSTIC_B64_RUN_RE = re.compile(
    r"[A-Za-z0-9+/]{14,}={0,2}|[A-Za-z0-9+/]{8,}={1,2}"
)
_PEM_KNOWN_COLON_DIAGNOSTIC_RE = re.compile(
    r"(?:make|Error): (?P<plain>.+)|"
    r"\[(?P<bracket_body>[A-Za-z0-9 /:.\-]+)\] (?P<bracketed>.+)|"
    r'open "(?P<opened_path>[^"\r\n]+)": (?P<opened>.+)'
)
_PEM_MAKE_TARGET_DIAGNOSTIC_RE = re.compile(
    r"make: \*{3} \[(?P<target>[A-Za-z0-9_.-]+)\] Error [0-9]+"
)
_PEM_QUOTE_OPEN_PREV = frozenset("([{<")
_PEM_QUOTE_CLOSE_NEXT = frozenset(",.;:!?)]}>")
_PEM_QUOTE_EDGE_OPERATORS = frozenset("&|+,")


def _has_unquoted_ascii_letter(text: str) -> bool:
  """Returns whether text has an ASCII letter outside a quoted span."""
  quote = ""
  has_letter = False
  for char in text:
    if char in ('"', "'"):
      quote = "" if quote == char else char if not quote else quote
    elif not quote and char.isascii() and char.isalpha():
      has_letter = True
  return has_letter and not quote


def _has_balanced_pem_follower_quotes(text: str) -> bool:
  """Returns whether quotes are balanced and have diagnostic boundaries."""
  quote = ""
  for idx, char in enumerate(text):
    if char in ('"', "'"):
      if quote and quote != char:
        continue
      prev = text[idx - 1] if idx else ""
      nxt = text[idx + 1] if idx + 1 < len(text) else ""
      if not quote:
        if (
            (idx and not (prev.isspace() or prev in _PEM_QUOTE_OPEN_PREV))
            or not nxt
            or nxt.isspace()
            or nxt in _PEM_QUOTE_CLOSE_NEXT
            or nxt in _PEM_QUOTE_EDGE_OPERATORS
        ):
          return False
        quote = char
      else:
        if (
            not prev
            or prev.isspace()
            or prev in _PEM_QUOTE_OPEN_PREV
            or prev in _PEM_QUOTE_EDGE_OPERATORS
            or (nxt and not (nxt.isspace() or nxt in _PEM_QUOTE_CLOSE_NEXT))
        ):
          return False
        quote = ""
  return not quote


def _has_forbidden_pem_container_delimiter(text: str) -> bool:
  """Rejects container syntax outside two positive diagnostic shapes."""
  if "{" in text or "}" in text:
    return True
  if "[" not in text and "]" not in text:
    return False
  bracketed = _PEM_BRACKETED_DIAGNOSTIC_RE.fullmatch(text)
  if bracketed is not None:
    return "[" in bracketed["body"] or "]" in bracketed["body"]
  return _PEM_MAKE_TARGET_DIAGNOSTIC_RE.fullmatch(text) is None


def _is_pem_diagnostic_text(text: str) -> bool:
  """Matches an unprefixed diagnostic phrase from the positive grammar."""
  match = _PEM_DIAGNOSTIC_TEXT_RE.fullmatch(text)
  return match is not None and _has_unquoted_ascii_letter(match["tail"])


def _is_strict_pem_diagnostic_follower(line: str) -> bool:
  """Allows a digit tail only before a strict, secret-free diagnostic."""
  text = line.lstrip(" ")
  if not text or "[REDACTED]" in text:
    return False
  if (
      any(unicodedata.category(char) in ("Cc", "Cf") for char in text)
      or "\\" in text
      or "`" in text
      or text.rstrip(" \r").endswith((":", "="))
      or not _has_balanced_pem_follower_quotes(text)
      or _has_forbidden_pem_container_delimiter(text)
      or _PEM_DIAGNOSTIC_FORBIDDEN_RE.search(text) is not None
      or _PEM_DIAGNOSTIC_B64_RUN_RE.search(text) is not None
      or _is_pem_truncated_end_line(text)
      or _apply_escaped_json_secret_rules(text) != text
      or _scrub_sensitive_kv_in_text(text) != text
  ):
    return False
  known = _PEM_KNOWN_COLON_DIAGNOSTIC_RE.fullmatch(text)
  make_target = _PEM_MAKE_TARGET_DIAGNOSTIC_RE.fullmatch(text)
  if make_target is not None and _might_contain_secret_or_kv(
      make_target["target"]
  ):
    return False
  if known is not None:
    suffix = known["plain"] or known["bracketed"] or known["opened"]
    if any(
        value is not None
        and (
            _might_contain_secret_or_kv(value)
            or _might_contain_kv(value + "\n")
        )
        for value in (known["bracket_body"], known["opened_path"])
    ) or (
        make_target is None
        and (
            _might_contain_secret_or_kv(suffix)
            or _might_contain_kv(suffix + "\n")
        )
    ):
      return False
  elif _might_contain_secret_or_kv(text) or _might_contain_kv(text + "\n"):
    return False
  if _is_pem_diagnostic_text(text):
    return True
  bracketed = _PEM_BRACKETED_DIAGNOSTIC_RE.fullmatch(text)
  if bracketed is not None:
    body = bracketed["body"]
    if _might_contain_kv(body + "\n"):
      return False
    return _PEM_DIAGNOSTIC_WORD_RE.fullmatch(
        body
    ) is not None or _is_pem_diagnostic_text(body)
  if len(text) < 2 or text[0] not in ('"', "'"):
    return False
  quote = text[0]
  if text[-1] != quote:
    return False
  if any(char in ('"', "'") for char in text[1:-1]):
    return False
  unwrapped = text[1:-1]
  return not _might_contain_kv(unwrapped + "\n") and _is_pem_diagnostic_text(
      unwrapped
  )


def _ends_with_pem_digit_tail(elem: str) -> bool:
  """Returns True when an element's last non-empty line is 1-3 digits."""
  s = _last_non_empty_boundary_line(elem)
  return s.isascii() and s.isdigit() and len(s) <= 3


_BOUNDARY_LINE_BREAKS = frozenset("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def _last_non_empty_boundary_line(text: str) -> str:
  """Returns the last non-empty line without splitting the whole string."""
  end = len(text)
  while end > 0:
    start = end - 1
    while start >= 0 and text[start] not in _BOUNDARY_LINE_BREAKS:
      start -= 1
    s = text[start + 1 : end].strip()
    if s:
      return s
    end = start
  return ""


def _bounded_pem_follower_from_strings(
    items: Sequence[Any],
    idx: int,
    *,
    following_line: str | None = None,
    separator: str = "\n",
    following_separator: str | None = None,
) -> str | None:
  """Joins a bounded follower window without hiding intervening blanks."""
  limit = _MAX_PEM_FOLLOWER_LINE_CHARS + 2
  parts: list[str] = []
  length = 0
  have_item = False
  while length < limit:
    is_following = False
    if idx < len(items):
      item = items[idx]
      if not isinstance(item, str):
        break
      idx += 1
    elif following_line is not None:
      item = following_line
      following_line = None
      is_following = True
    else:
      break
    if have_item:
      item_separator = (
          following_separator
          if is_following and following_separator is not None
          else separator
      )
      take_separator = item_separator[: limit - length]
      parts.append(take_separator)
      length += len(take_separator)
      if length >= limit:
        break
    take = item[: limit - length]
    parts.append(take)
    length += len(take)
    have_item = True
    if len(take) < len(item) or take.strip(" \r\n"):
      break
  return "".join(parts) if have_item else None


def _next_non_empty_string(items: Sequence[Any], idx: int) -> str | None:
  """Returns the next non-empty contiguous string item at or after ``idx``."""
  while idx < len(items) and isinstance(items[idx], str):
    if items[idx].strip():
      return items[idx]
    idx += 1
  return None


def _scan_pem_truncated_lines(
    lines: Sequence[str],
    start_idx: int,
    *,
    initial_saw_body: bool = False,
    following_line: str | None = None,
) -> tuple[int, bool, bool, bool]:
  """Scans truncated PEM body/header lines and optional partial footer.

  Returns ``(last_consumed_idx, saw_footer, has_trailing_text, saw_body)``.
  """
  last_consumed = start_idx - 1
  saw_body = initial_saw_body
  idx = start_idx
  n = len(lines)
  while idx < n:
    line = lines[idx]
    if _is_pem_truncated_end_line(line):
      has_trailing = any(ln.strip() for ln in lines[idx + 1 :])
      return idx, True, has_trailing, saw_body
    if _is_pem_truncated_cont_line(line, saw_body=saw_body):
      s = line.strip()
      is_tiny_tail = _is_pem_unpadded_short_token(s)
      nxt_idx = (
          _next_non_empty_line_idx(lines, idx + 1) if is_tiny_tail else None
      )
      follower_items: Sequence[str] = lines
      follower_idx = idx + 1
      if follower_idx == n and line.endswith(_PEM_LINE_END_CHARS):
        follower_items = [""]
        follower_idx = 0
      nxt_line = (
          _bounded_pem_follower_from_strings(
              follower_items,
              follower_idx,
              following_line=following_line,
              separator="",
              following_separator="\n",
          )
          if is_tiny_tail
          else None
      )
      if (
          is_tiny_tail
          and not line.endswith(("\r", "\r\n"))
          and not _pem_follower_has_cr_boundary(nxt_line)
          and _is_pem_digit_tail_before_text(s, nxt_line)
      ):
        return last_consumed, False, True, saw_body
      if _PEM_RFC1421_HDR_RE.match(s) is None:
        saw_body = True
      last_consumed = idx
      if is_tiny_tail:
        if nxt_idx is not None and _is_pem_truncated_end_line(lines[nxt_idx]):
          has_trailing = any(ln.strip() for ln in lines[nxt_idx + 1 :])
          return nxt_idx, True, has_trailing, saw_body
        return last_consumed, False, nxt_idx is not None, saw_body
      idx += 1
      continue
    if not line.strip():
      idx += 1
      continue
    if _is_pem_b64_safe_peek_candidate(line):
      nxt_idx = _next_non_empty_line_idx(lines, idx + 1)
      if nxt_idx is not None and _is_strong_pem_body_or_end(lines[nxt_idx]):
        last_consumed = idx
        saw_body = True
        idx += 1
        continue
    return last_consumed, False, True, saw_body
  return last_consumed, False, False, saw_body


_PEM_LINE_END_CHARS = ("\n", "\r", "\u2028", "\u2029")


def _pem_chunk_bounds(chunk: str) -> tuple[bool, int]:
  """Returns ``(has_end_marker, last_eol_offset)`` for a PEM scan chunk."""
  return (
      "-----END " in chunk,
      max((chunk.rfind(c) for c in _PEM_LINE_END_CHARS), default=-1),
  )


def _iter_pem_line_spans(text: str, pos: int) -> tuple[int, int, str]:
  """Returns ``(line_end_no_eol, next_pos, eol_sep)`` starting at ``pos``."""
  n = len(text)
  i = pos
  while i < n:
    ch = text[i]
    if ch == "\r":
      nxt = i + 2 if (i + 1 < n and text[i + 1] == "\n") else i + 1
      return i, nxt, text[i:nxt]
    if ch in ("\n", "\u2028", "\u2029"):
      return i, i + 1, ch
    i += 1
  return n, n, "\n"


def _first_non_empty_pem_line(text: str) -> str:
  """Returns the first non-empty line using only PEM line separators."""
  pos = 0
  while pos < len(text):
    line_end, next_pos, _ = _iter_pem_line_spans(text, pos)
    line = text[pos:line_end].strip()
    if line:
      return line
    pos = next_pos
  return ""


def _has_non_ws(text: str, start: int) -> bool:
  """Returns True if any non-whitespace char exists in text[start:]."""
  n = len(text)
  i = start
  while i < n:
    if not text[i].isspace():
      return True
    i += 1
  return False


def _scan_pem_truncated_tail_offset(
    text: str, start: int, *, following_line: str | None = None
) -> tuple[int, bool, bool, str, bool]:
  """Scans multiline truncated PEM tail from ``start`` in O(consumed_bytes).

  Returns ``(resume_pos, saw_footer, has_trailing, prepend_sep, saw_body)``.
  """
  n = len(text)
  if start >= n:
    return n, False, False, "", False
  # Advance past rest of BEGIN line (line 0).
  _, pos, last_sep = _iter_pem_line_spans(text, start)
  saw_body = False
  last_consumed_sep = last_sep
  consumed_any = False
  resume_after = pos
  while pos < n:
    line_end, next_pos, line_sep = _iter_pem_line_spans(text, pos)
    line = text[pos:line_end]
    if _is_pem_truncated_end_line(line):
      return next_pos, True, _has_non_ws(text, next_pos), line_sep, saw_body
    if _is_pem_truncated_cont_line(line, saw_body=saw_body):
      s = line.strip()
      is_tiny_tail = _is_pem_unpadded_short_token(s)
      p2 = next_pos
      nxt_line: str | None = None
      if is_tiny_tail:
        if p2 == n:
          follower_parts = [""] if line_end < n else []
        else:
          follower_parts = [text[p2 : p2 + _MAX_PEM_FOLLOWER_LINE_CHARS + 2]]
        nxt_line = _bounded_pem_follower_from_strings(
            follower_parts,
            0,
            following_line=following_line,
        )
      if (
          is_tiny_tail
          # Match the scalar fallback: after a literal Unicode line separator,
          # a quoted follower is not strong enough to expose a digit tail.
          and not (
              line_sep in ("\u2028", "\u2029")
              and nxt_line is not None
              and any(quote in nxt_line for quote in ('"', "'"))
          )
          and not line_sep.startswith("\r")
          and not _pem_follower_has_cr_boundary(nxt_line)
          and _is_pem_digit_tail_before_text(s, nxt_line)
      ):
        return resume_after, False, True, last_consumed_sep, saw_body
      if _PEM_RFC1421_HDR_RE.match(s) is None:
        saw_body = True
      consumed_any = True
      last_consumed_sep = line_sep
      resume_after = next_pos
      if is_tiny_tail:
        while p2 < n:
          l2_end, n2_pos, l2_sep = _iter_pem_line_spans(text, p2)
          l2 = text[p2:l2_end]
          if not l2.strip():
            p2 = n2_pos
            continue
          if _is_pem_truncated_end_line(l2):
            return n2_pos, True, _has_non_ws(text, n2_pos), l2_sep, saw_body
          return resume_after, False, True, last_consumed_sep, saw_body
        return n, False, False, "", saw_body
      pos = next_pos
      continue
    if not line.strip():
      pos = next_pos
      continue
    if _is_pem_b64_safe_peek_candidate(line):
      p2 = next_pos
      nxt_line: str | None = None
      while p2 < n:
        l2_end, n2_pos, _ = _iter_pem_line_spans(text, p2)
        cand = text[p2:l2_end]
        if cand.strip():
          nxt_line = cand
          break
        p2 = n2_pos
      if nxt_line is not None and _is_strong_pem_body_or_end(nxt_line):
        consumed_any = True
        saw_body = True
        last_consumed_sep = line_sep
        resume_after = next_pos
        pos = next_pos
        continue
    if not consumed_any:
      return pos, False, True, last_sep, saw_body
    return resume_after, False, True, last_consumed_sep, saw_body
  return n, False, False, "", saw_body


def _classify_pem_array_cont_elem(
    elem: str,
    *,
    saw_body: bool = False,
    next_non_empty_elem: str | None = None,
) -> tuple[str, str, bool]:
  """Classifies an array element following an unclosed PEM header.

  Returns ``(kind, tail_suffix, element_adds_body)``.
  """
  elem = _normalize_pem_header_unicode_spaces(elem)
  if any(c in elem for c in _PEM_LINE_END_CHARS):
    sub_lines: list[str] = []
    pos = 0
    while pos < len(elem):
      _, next_pos, _ = _iter_pem_line_spans(elem, pos)
      sub_lines.append(elem[pos:next_pos])
      pos = next_pos
    sub_last, saw_footer, has_trailing, sub_saw_body = (
        _scan_pem_truncated_lines(
            sub_lines,
            0,
            initial_saw_body=saw_body,
            following_line=next_non_empty_elem,
        )
    )
    if sub_last >= 0:
      if has_trailing:
        rem = "".join(sub_lines[sub_last + 1 :])
        last_sub = sub_lines[sub_last]
        line_end, next_pos, _ = _iter_pem_line_spans(last_sub, 0)
        sep = last_sub[line_end:next_pos] or "\n"
        suffix = sep + rem
        return "TAIL", suffix, sub_saw_body
      return ("END" if saw_footer else "CONT"), "", sub_saw_body
    return ("STOP" if has_trailing else "BLANK"), "", False
  if _PEM_BEGIN_RE.search(elem) is not None:
    return "BEGIN", "", False
  if _is_pem_truncated_end_line(elem):
    return "END", "", False
  if _is_pem_truncated_cont_line(elem, saw_body=saw_body):
    s = elem.strip()
    if not _pem_follower_has_cr_boundary(
        next_non_empty_elem
    ) and _is_pem_digit_tail_before_text(s, next_non_empty_elem):
      return "STOP", "", False
    is_body = _PEM_RFC1421_HDR_RE.match(s) is None
    is_tiny_tail = _is_pem_unpadded_short_token(s)
    return ("TINY_TAIL" if is_tiny_tail else "CONT"), "", is_body
  if not elem.strip():
    return "BLANK", "", False
  if (
      next_non_empty_elem is not None
      and _is_pem_b64_safe_peek_candidate(elem)
      and _is_strong_pem_body_or_end(
          next(
              (ln for ln in next_non_empty_elem.splitlines() if ln.strip()),
              "",
          )
          if any(c in next_non_empty_elem for c in _PEM_LINE_END_CHARS)
          else next_non_empty_elem
      )
  ):
    return "CONT", "", True
  return "STOP", "", False


def _is_serialized_json_container(text: str) -> bool:
  """Returns whether one sequence element is a complete JSON object/array."""
  stripped = text.strip()
  if not stripped or stripped[0] not in "[{" or stripped[-1] not in "]}":
    return False
  try:
    value = json.loads(stripped)
  except (json.JSONDecodeError, UnicodeDecodeError):
    return False
  return isinstance(value, (dict, list))


def _redact_pem_spans_in_sequence(items: list[Any]) -> list[Any]:
  """Collapses line-split PEM private key spans across sequence elements in O(N)."""
  has_begin = False
  for item in items:
    normalized_item = (
        _normalize_pem_header_unicode_spaces(item)
        if isinstance(item, str)
        else item
    )
    if (
        isinstance(normalized_item, str)
        and "-----BEGIN" in normalized_item
        and _PEM_BEGIN_RE.search(normalized_item) is not None
        and not _is_serialized_json_container(normalized_item)
    ):
      has_begin = True
      break
  if not has_begin:
    return items

  out: list[Any] = []
  n = len(items)
  i = 0
  while i < n:
    item = items[i]
    normalized_item = (
        _normalize_pem_header_unicode_spaces(item)
        if isinstance(item, str)
        else item
    )
    if not (
        isinstance(normalized_item, str)
        and "-----BEGIN" in normalized_item
        and _PEM_BEGIN_RE.search(normalized_item) is not None
        and not _is_serialized_json_container(normalized_item)
    ):
      out.append(item)
      i += 1
      continue

    parts: list[str] = []
    cur_chunk = normalized_item
    chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
    scan_off = 0
    next_idx = i + 1
    following_idx = -1
    following_line: str | None = None
    while True:
      m_begin = _PEM_BEGIN_RE.search(cur_chunk, scan_off)
      if m_begin is None:
        parts.append(cur_chunk[scan_off:])
        break
      parts.append(cur_chunk[scan_off : m_begin.start()])
      m_next_b_in_chunk = _PEM_BEGIN_RE.search(cur_chunk, m_begin.end())
      end_bound = (
          m_next_b_in_chunk.start()
          if m_next_b_in_chunk is not None
          else len(cur_chunk)
      )
      m_same_end = (
          _PEM_END_RE.search(cur_chunk, m_begin.end(), end_bound)
          if chunk_has_end
          else None
      )
      if m_same_end is not None:
        parts.append("[REDACTED]")
        scan_off = m_same_end.end()
        continue

      matched_end = False
      if m_next_b_in_chunk is None:
        j = next_idx
        while j < n and isinstance(items[j], str):
          elem_j = _normalize_pem_header_unicode_spaces(items[j])
          m_end = _PEM_END_RE.search(elem_j)
          m_next_b = _PEM_BEGIN_RE.search(elem_j)
          if m_end is not None and (
              m_next_b is None or m_end.start() < m_next_b.start()
          ):
            parts.append("[REDACTED]")
            cur_chunk = elem_j
            chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
            scan_off = m_end.end()
            next_idx = j + 1
            matched_end = True
            break
          if m_next_b is not None:
            break
          j += 1
      if matched_end:
        continue

      if m_begin.end() <= chunk_last_eol and following_idx != next_idx:
        following_line = _bounded_pem_follower_from_strings(items, next_idx)
        following_idx = next_idx
      tail_start, saw_footer, has_trailing, sep, tail_saw_body = (
          _scan_pem_truncated_tail_offset(
              cur_chunk,
              m_begin.end(),
              following_line=following_line,
          )
          if m_begin.end() <= chunk_last_eol
          else (len(cur_chunk), False, False, "", False)
      )
      if has_trailing:
        parts.append("[REDACTED]")
        if tail_start < len(cur_chunk):
          parts.append(sep)
        scan_off = tail_start
        continue
      if saw_footer:
        parts.append("[REDACTED]")
        break
      if m_next_b_in_chunk is not None:
        parts.append("[REDACTED]")
        scan_off = m_next_b_in_chunk.start()
        continue

      last_consumed = next_idx - 1
      k = next_idx
      saw_body = tail_saw_body
      tail_suffix = ""
      while k < n and isinstance(items[k], str):
        # Peek at most 1 non-empty string element ahead only if needed.
        nxt_non_empty: str | None = None
        if _ends_with_pem_digit_tail(items[k]):
          nxt_non_empty = _bounded_pem_follower_from_strings(items, k + 1)
        elif _is_pem_b64_safe_peek_candidate(items[k]):
          nxt_non_empty = _next_non_empty_string(items, k + 1)
        kind, extra, adds_body = _classify_pem_array_cont_elem(
            items[k], saw_body=saw_body, next_non_empty_elem=nxt_non_empty
        )
        if adds_body:
          saw_body = True
        if kind == "END":
          last_consumed = k
          break
        if kind == "TAIL":
          last_consumed = k
          tail_suffix = extra
          break
        if kind == "TINY_TAIL":
          last_consumed = k
          p2 = k + 1
          while p2 < n and isinstance(items[p2], str) and not items[p2].strip():
            p2 += 1
          if p2 < n and isinstance(items[p2], str):
            first_non_empty = _first_non_empty_pem_line(items[p2])
            if _PEM_END_RE.search(
                first_non_empty
            ) is not None or _is_pem_truncated_end_line(first_non_empty):
              next_kind, next_extra, _ = _classify_pem_array_cont_elem(
                  items[p2], saw_body=True
              )
              if next_kind in ("END", "TAIL"):
                last_consumed = p2
                tail_suffix = next_extra
          break
        if kind == "CONT":
          last_consumed = k
          k += 1
          continue
        if kind == "BLANK":
          k += 1
          continue
        break
      parts.append("[REDACTED]")
      next_idx = last_consumed + 1
      if tail_suffix:
        cur_chunk = tail_suffix
        chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
        scan_off = 0
        continue
      break

    out.append("".join(parts))
    i = next_idx
  return out


def _scan_json_dq_end(
    text: str, start: int, *, quote_bs: int = 0
) -> int | None:
  """Returns index right after closing quote of a JSON string, or None."""
  n = len(text)
  if quote_bs == 0:
    i = start + 1
    while i < n:
      ch = text[i]
      if ch == "\\":
        i += 2
        continue
      if ch == '"':
        return i + 1
      if ch in ("\n", "\r"):
        return None
      i += 1
    return None
  if start + 1 >= n or text[start] != "\\" or text[start + 1] != '"':
    return None
  i = start + 2
  while i < n:
    ch = text[i]
    if ch == "\\":
      bs = 0
      while i + bs < n and text[i + bs] == "\\":
        bs += 1
      if i + bs < n and text[i + bs] == '"':
        if bs % 4 == 1:
          return i + bs + 1
        if bs % 2 == 0:
          return None
        i += bs + 1
        continue
      i += bs
      continue
    if ch in ('"', "\n", "\r"):
      return None
    i += 1
  return None


def _decode_json_array_elem(raw_tok: str, quote_bs: int) -> str | None:
  """Decodes a raw JSON array string token at unescaped or escaped depth."""
  if quote_bs == 0:
    if "\\" not in raw_tok:
      return raw_tok[1:-1]
    try:
      val = json.loads(raw_tok)
    except ValueError:
      return None
    return val if isinstance(val, str) else None
  try:
    inner = json.loads('"' + raw_tok + '"')
    if not isinstance(inner, str):
      return None
    val = json.loads(inner)
  except ValueError:
    return None
  return val if isinstance(val, str) else None


def _encode_json_array_elem(val: str, quote_bs: int) -> str:
  """Encodes a string value as a JSON array element at the given depth."""
  encoded = json.dumps(val, ensure_ascii=False)
  if quote_bs == 0:
    return encoded
  return json.dumps(encoded, ensure_ascii=False)[1:-1]


def _skip_json_array_ws(text: str, i: int, quote_bs: int) -> int:
  """Skips literal or single-escaped whitespace forward in a JSON array."""
  n = len(text)
  while i < n:
    ch = text[i]
    if ch in (" ", "\t", "\r", "\n"):
      i += 1
    elif (
        quote_bs == 1
        and ch == "\\"
        and i + 1 < n
        and text[i + 1] in ("t", "r", "n")
    ):
      i += 2
    else:
      break
  return i


def _skip_json_array_ws_back(text: str, i: int, quote_bs: int) -> int:
  """Skips literal or single-escaped whitespace backward in a JSON array."""
  while i >= 0:
    ch = text[i]
    if ch in (" ", "\t", "\r", "\n"):
      i -= 1
    elif (
        quote_bs == 1
        and ch in ("t", "r", "n")
        and i - 1 >= 0
        and text[i - 1] == "\\"
    ):
      bs = 0
      p = i - 1
      while p >= 0 and text[p] == "\\":
        bs += 1
        p -= 1
      if bs % 2 == 1:
        i -= 2
      else:
        break
    else:
      break
  return i


def _next_json_array_str_elem(
    text: str, pos: int, *, quote_bs: int = 0
) -> tuple[int, int, str] | None:
  """Reads the next ', \"...\"' JSON array string element starting at pos."""
  n = len(text)
  i = _skip_json_array_ws(text, pos, quote_bs)
  if i >= n or text[i] != ",":
    return None
  i = _skip_json_array_ws(text, i + 1, quote_bs)
  if quote_bs == 0:
    if i >= n or text[i] != '"':
      return None
  else:
    if i + 1 >= n or text[i : i + 2] != '\\"':
      return None
  q_end = _scan_json_dq_end(text, i, quote_bs=quote_bs)
  if q_end is None:
    return None
  after = _skip_json_array_ws(text, q_end, quote_bs)
  if after < n and text[after] not in (",", "]"):
    return None
  val = _decode_json_array_elem(text[i:q_end], quote_bs)
  if val is None:
    return None
  return i, q_end, val


def _bounded_json_array_pem_follower(
    text: str, pos: int, *, quote_bs: int = 0
) -> str | None:
  """Returns a bounded follower without dropping blank array elements."""
  elems: list[str] = []
  length = 0
  limit = _MAX_PEM_FOLLOWER_LINE_CHARS + 2
  while length < limit:
    elem = _next_json_array_str_elem(text, pos, quote_bs=quote_bs)
    if elem is None:
      break
    elems.append(elem[2])
    length += len(elem[2]) + (1 if len(elems) > 1 else 0)
    pos = elem[1]
    if elem[2].strip(" \r\n"):
      break
  return _bounded_pem_follower_from_strings(elems, 0)


def _scrub_json_array_pem_spans(text: str) -> str:
  """Collapses line-split PEM spans in raw JSON array text fallbacks in O(N)."""
  begin_marker = "-----BEGIN"
  if begin_marker not in text:
    return text
  out: list[str] = []
  emit_idx = 0
  search_pos = 0
  min_scan_floor = 0
  n = len(text)
  while search_pos < n:
    b_pos = text.find(begin_marker, search_pos)
    if b_pos == -1:
      break
    floor = max(emit_idx, min_scan_floor)
    q_start = -1
    quote_bs = 0
    scan = b_pos - 1
    while scan >= floor:
      ch = text[scan]
      if ch in _PEM_LINE_END_CHARS:
        break
      if ch == '"':
        bs = 0
        p = scan - 1
        while p >= floor and text[p] == "\\":
          bs += 1
          p -= 1
        if bs % 2 == 0:
          q_start = scan
          quote_bs = 0
          break
        if bs == 1:
          q_start = scan - 1
          quote_bs = 1
          break
        scan = p
        continue
      scan -= 1
    if q_start < floor:
      search_pos = b_pos + len(begin_marker)
      min_scan_floor = max(min_scan_floor, search_pos)
      continue

    q_end = _scan_json_dq_end(text, q_start, quote_bs=quote_bs)
    if q_end is None or q_end <= b_pos:
      search_pos = b_pos + len(begin_marker)
      min_scan_floor = max(min_scan_floor, search_pos)
      continue

    prev = _skip_json_array_ws_back(text, q_start - 1, quote_bs)
    after = _skip_json_array_ws(text, q_end, quote_bs)
    if (
        prev < 0
        or text[prev] not in ("[", ",")
        or after >= n
        or text[after] not in (",", "]")
    ):
      search_pos = max(b_pos + len(begin_marker), q_end)
      min_scan_floor = max(min_scan_floor, q_end)
      continue

    cur_val = _decode_json_array_elem(text[q_start:q_end], quote_bs)
    if cur_val is not None:
      cur_val = _normalize_pem_header_unicode_spaces(cur_val)
    if cur_val is None or _PEM_BEGIN_RE.search(cur_val) is None:
      search_pos = max(b_pos + len(begin_marker), q_end)
      min_scan_floor = max(min_scan_floor, q_end)
      continue

    cur_end = q_end
    cur_parts: list[str] = []
    cur_chunk = cur_val
    chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
    scan_off = 0
    following_end = -1
    following_line: str | None = None
    while True:
      m_begin = _PEM_BEGIN_RE.search(cur_chunk, scan_off)
      if m_begin is None:
        cur_parts.append(cur_chunk[scan_off:])
        break
      cur_parts.append(cur_chunk[scan_off : m_begin.start()])
      m_next_b_in_chunk = _PEM_BEGIN_RE.search(cur_chunk, m_begin.end())
      end_bound = (
          m_next_b_in_chunk.start()
          if m_next_b_in_chunk is not None
          else len(cur_chunk)
      )
      m_same_end = (
          _PEM_END_RE.search(cur_chunk, m_begin.end(), end_bound)
          if chunk_has_end
          else None
      )
      if m_same_end is not None:
        cur_parts.append("[REDACTED]")
        scan_off = m_same_end.end()
        continue

      matched_end = False
      if m_next_b_in_chunk is None:
        scan_end = cur_end
        while True:
          nxt = _next_json_array_str_elem(text, scan_end, quote_bs=quote_bs)
          if nxt is None:
            break
          _, e_end, e_val = nxt
          e_val = _normalize_pem_header_unicode_spaces(e_val)
          m_end = _PEM_END_RE.search(e_val)
          m_next_b = _PEM_BEGIN_RE.search(e_val)
          if m_end is not None and (
              m_next_b is None or m_end.start() < m_next_b.start()
          ):
            cur_parts.append("[REDACTED]")
            cur_chunk = e_val
            chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
            scan_off = m_end.end()
            cur_end = e_end
            matched_end = True
            break
          if m_next_b is not None:
            break
          scan_end = e_end
      if matched_end:
        continue

      if m_begin.end() <= chunk_last_eol and following_end != cur_end:
        following_line = _bounded_json_array_pem_follower(
            text, cur_end, quote_bs=quote_bs
        )
        following_end = cur_end
      tail_start, saw_footer, has_trailing, sep, tail_saw_body = (
          _scan_pem_truncated_tail_offset(
              cur_chunk,
              m_begin.end(),
              following_line=following_line,
          )
          if m_begin.end() <= chunk_last_eol
          else (len(cur_chunk), False, False, "", False)
      )
      if has_trailing:
        cur_parts.append("[REDACTED]")
        if tail_start < len(cur_chunk):
          cur_parts.append(sep)
        scan_off = tail_start
        continue
      if saw_footer:
        cur_parts.append("[REDACTED]")
        break
      if m_next_b_in_chunk is not None:
        cur_parts.append("[REDACTED]")
        scan_off = m_next_b_in_chunk.start()
        continue

      last_consumed_end = cur_end
      scan_end = cur_end
      saw_body = tail_saw_body
      tail_suffix = ""
      prefetched: tuple[int, int, str] | None = None
      while True:
        nxt = (
            prefetched
            if prefetched is not None
            else _next_json_array_str_elem(text, scan_end, quote_bs=quote_bs)
        )
        prefetched = None
        if nxt is None:
          break
        _, e_end, e_val = nxt
        e_val = _normalize_pem_header_unicode_spaces(e_val)
        nxt_non_empty: str | None = None
        if _ends_with_pem_digit_tail(e_val):
          nxt_non_empty = _bounded_json_array_pem_follower(
              text, e_end, quote_bs=quote_bs
          )
        elif _is_pem_b64_safe_peek_candidate(e_val):
          probe_pos = e_end
          while True:
            nxt2 = _next_json_array_str_elem(text, probe_pos, quote_bs=quote_bs)
            if nxt2 is None:
              break
            if nxt2[2].strip():
              nxt_non_empty = nxt2[2]
              prefetched = nxt2
              break
            probe_pos = nxt2[1]
        kind, extra, adds_body = _classify_pem_array_cont_elem(
            e_val, saw_body=saw_body, next_non_empty_elem=nxt_non_empty
        )
        if adds_body:
          saw_body = True
        if kind == "END":
          last_consumed_end = e_end
          break
        if kind == "TAIL":
          last_consumed_end = e_end
          tail_suffix = extra
          break
        if kind == "TINY_TAIL":
          last_consumed_end = e_end
          probe_pos = e_end
          while True:
            nxt2 = _next_json_array_str_elem(text, probe_pos, quote_bs=quote_bs)
            if nxt2 is None:
              break
            if nxt2[2].strip():
              first_non_empty = _first_non_empty_pem_line(nxt2[2])
              if _PEM_END_RE.search(
                  first_non_empty
              ) is not None or _is_pem_truncated_end_line(first_non_empty):
                next_kind, next_extra, _ = _classify_pem_array_cont_elem(
                    nxt2[2], saw_body=True
                )
                if next_kind in ("END", "TAIL"):
                  last_consumed_end = nxt2[1]
                  tail_suffix = next_extra
              break
            probe_pos = nxt2[1]
          break
        if kind == "CONT":
          last_consumed_end = e_end
          scan_end = e_end
          continue
        if kind == "BLANK":
          scan_end = e_end
          continue
        break
      cur_parts.append("[REDACTED]")
      cur_end = last_consumed_end
      if tail_suffix:
        cur_chunk = tail_suffix
        chunk_has_end, chunk_last_eol = _pem_chunk_bounds(cur_chunk)
        scan_off = 0
        continue
      break

    out.append(text[emit_idx:q_start])
    out.append(_encode_json_array_elem("".join(cur_parts), quote_bs))
    emit_idx = cur_end
    search_pos = cur_end
    min_scan_floor = cur_end

  if emit_idx == 0:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


_PEM_FALLBACK_BOUNDARY_RE = re.compile(r"[\r\n\u2028\u2029\f\x85]")


def _scan_pem_fallback_line(
    text: str,
    pos: int,
    *,
    stop: int | None = None,
    allow_embedded_quotes: bool = False,
    allow_escaped_quotes: bool = False,
    escape_depth: int = 0,
) -> tuple[int, int, bool]:
  """Scans one logical line in plaintext or JSON-escaped text."""
  n = len(text) if stop is None else min(len(text), stop)
  i = pos
  while i < n:
    ch = text[i]
    if ch == "\r":
      nxt = i + 2 if (i + 1 < n and text[i + 1] == "\n") else i + 1
      return i, nxt, False
    if ch in ("\f", "\x85"):
      suffix_start = i + 1
      suffix_stop = min(n, suffix_start + _MAX_PEM_FOLLOWER_LINE_CHARS + 1)
      boundary = _PEM_FALLBACK_BOUNDARY_RE.search(
          text, suffix_start, suffix_stop
      )
      suffix_end = boundary.start() if boundary is not None else suffix_stop
      suffix_is_bounded = not (boundary is None and suffix_stop < n) and not (
          boundary is not None and boundary.group(0) in ("\f", "\x85")
      )
      if not suffix_is_bounded:
        i += 1
        continue
      prefix_len = i - pos
      prefix_is_pem = prefix_len > _MAX_PEM_FOLLOWER_LINE_CHARS or (
          prefix_len > 0
          and _is_pem_truncated_cont_line(text[pos:i].strip(), saw_body=True)
      )
      if prefix_is_pem and _is_strict_pem_diagnostic_follower(
          text[suffix_start:suffix_end]
      ):
        return i, i + 1, False
    if ch in ("\n", "\u2028", "\u2029"):
      return i, i + 1, False
    if ch == '"':
      if allow_embedded_quotes:
        i += 1
        continue
      return i, i, True
    if ch == "\\":
      bs = 0
      while i + bs < n and text[i + bs] == "\\":
        bs += 1
      j = i + bs
      if j < n and text[j] == '"':
        skip_escaped_quote = allow_escaped_quotes and (
            (escape_depth == 2 and bs % 4 == 3)
            or (escape_depth != 2 and bs % 2 == 1)
        )
        if allow_embedded_quotes or skip_escaped_quote:
          i = j + 1
          continue
        if bs % 2 == 0:
          return j, j, True
        return j - 1, j - 1, True
      if j < n and text[j] in ("r", "n") and (bs % 2 == 1 or bs == 2):
        line_end = i if bs == 2 else j - 1
        nxt = j + 1
        if text[j] == "r":
          if bs == 2:
            if nxt + 2 < n and text[nxt : nxt + 3] == "\\\\n":
              nxt += 3
          elif nxt + 1 < n and text[nxt] == "\\" and text[nxt + 1] == "n":
            nxt += 2
        return line_end, nxt, False
      i = j
      continue
    i += 1
  return n, n, True


def _escaped_pem_line_break_depth(
    text: str, pos: int, *, block_escape_depth: int = 0
) -> int:
  """Returns the JSON escape depth of the line break before ``pos``."""
  if pos and text[pos - 1] in ("\u2028", "\u2029"):
    return block_escape_depth
  if pos < 2 or text[pos - 1] not in ("r", "n"):
    return 0
  marker_pos = pos - 1
  i = marker_pos - 1
  while i >= 0 and text[i] == "\\":
    i -= 1
  backslashes = marker_pos - 1 - i
  if backslashes == 2:
    return 2
  if backslashes % 2 == 1:
    return 1
  return 0


def _bounded_pem_fallback_follower(
    text: str,
    pos: int,
    *,
    escape_depth: int,
    allow_plain_quotes: bool = True,
) -> str | None:
  """Returns a bounded raw follower while preserving skipped prefixes."""
  if escape_depth not in (0, 1, 2):
    return None
  raw_chars_per_codepoint = (1, 12, 14)[escape_depth]
  raw_limit = (_MAX_PEM_FOLLOWER_LINE_CHARS + 2) * raw_chars_per_codepoint
  stop = min(len(text), pos + raw_limit)
  scan_pos = pos
  while scan_pos < stop:
    line_end, next_pos, hit_quote = _scan_pem_fallback_line(
        text,
        scan_pos,
        stop=stop,
        allow_embedded_quotes=escape_depth == 0 and allow_plain_quotes,
        allow_escaped_quotes=True,
        escape_depth=escape_depth,
    )
    if not allow_plain_quotes:
      single_quote_pos = text.find("'", scan_pos, line_end)
      if single_quote_pos != -1:
        line_end = single_quote_pos
        next_pos = single_quote_pos
        hit_quote = True
    candidate = text[scan_pos:line_end]
    if candidate.strip(" ") or hit_quote or next_pos <= scan_pos:
      if line_end == stop and stop < len(text):
        return None
      if (
          hit_quote
          and line_end < stop
          and (escape_depth >= 1 or not allow_plain_quotes)
          and not _pem_quote_is_clean_json_termination(text, line_end, stop)
      ):
        return None
      return text[pos : min(next_pos, stop)]
    scan_pos = next_pos
  if stop < len(text):
    return None
  return text[pos:stop]


def _mask_json_escapes_for_pem_marker_scan(text: str) -> str:
  """Masks the final valid JSON escape at every nesting depth."""
  chars: list[str] | None = None
  pos = text.find("\\")
  while pos != -1:
    run_end = pos + 1
    while run_end < len(text) and text[run_end] == "\\":
      run_end += 1
    escape_end = run_end
    if run_end < len(text):
      marker = text[run_end]
      # A run can become active after one or more enclosing JSON strings are
      # decoded. Mask the final escape at every depth so a marker such as
      # ``\\\\nPassword`` cannot hide the forbidden word boundary.
      if marker in "nrtbf":
        escape_end = run_end + 1
      elif (
          marker == "u"
          and run_end + 5 <= len(text)
          and all(
              ch in "0123456789abcdefABCDEF"
              for ch in text[run_end + 1 : run_end + 5]
          )
      ):
        escape_end = run_end + 5
    if escape_end > run_end:
      if chars is None:
        chars = list(text)
      for idx in range(run_end - 1, escape_end):
        chars[idx] = " "
      pos = text.find("\\", escape_end)
    else:
      pos = text.find("\\", run_end)
  return text if chars is None else "".join(chars)


def _pem_quote_is_clean_json_termination(
    text: str, line_end: int, stop: int
) -> bool:
  """Returns whether a follower quote cleanly ends a JSON string value."""
  quote_pos = text.find('"', line_end, min(stop, line_end + 4))
  if quote_pos == -1:
    return False
  structural_pos = quote_pos + 1
  while structural_pos < stop and text[structural_pos] in " \t":
    structural_pos += 1
  if structural_pos >= stop or text[structural_pos] not in ",}]":
    return False
  remainder = text[quote_pos + 1 : stop]
  if _PEM_DIAGNOSTIC_FORBIDDEN_RE.search(remainder) is not None:
    return False
  marker_view = _mask_json_escapes_for_pem_marker_scan(remainder)
  if _PEM_DIAGNOSTIC_FORBIDDEN_RE.search(marker_view) is not None:
    return False
  return True


def _scrub_truncated_pem_lines_fallback(text: str) -> str:
  """Redacts truncated PEM private key blocks in non-array fallback text."""
  scan_text = _pem_header_scan_view(text)
  if _PEM_BEGIN_RE.search(scan_text) is None:
    return text
  out: list[str] = []
  emit_idx = 0
  search_pos = 0
  n = len(text)
  while search_pos < n:
    m_begin = _PEM_BEGIN_RE.search(scan_text, search_pos)
    if m_begin is None:
      break
    last_end = m_begin.end()
    line_end, next_pos, hit_quote = _scan_pem_fallback_line(text, last_end)
    block_escape_depth = _escaped_pem_line_break_depth(text, next_pos)
    rest = text[last_end:line_end]
    m_same_end = _PEM_END_RE.search(scan_text[last_end:line_end])
    stop_pos = next_pos
    saw_body = False
    if m_same_end is not None:
      last_end = last_end + m_same_end.end()
      stop_pos = last_end
    elif rest.strip():
      if _is_pem_truncated_cont_line(rest, saw_body=False):
        if _PEM_RFC1421_HDR_RE.match(rest.strip()) is None:
          saw_body = True
        last_end = line_end
      elif _is_pem_truncated_end_line(rest):
        last_end = last_end + len(rest.rstrip(" \t"))
        hit_quote = True
        stop_pos = last_end
      else:
        hit_quote = True
        stop_pos = last_end

    if not hit_quote and m_same_end is None:
      cur_pos = next_pos
      while cur_pos < n:
        l_end, nxt_pos, l_hit_quote = _scan_pem_fallback_line(text, cur_pos)
        line_escape_depth = _escaped_pem_line_break_depth(
            text, nxt_pos, block_escape_depth=block_escape_depth
        )
        if line_escape_depth:
          block_escape_depth = line_escape_depth
        line_text = text[cur_pos:l_end]
        scan_line_text = scan_text[cur_pos:l_end]
        m_end = _PEM_END_RE.search(scan_line_text)
        m_next_b = _PEM_BEGIN_RE.search(scan_line_text)
        if m_end is not None and (
            m_next_b is None or m_end.start() < m_next_b.start()
        ):
          last_end = cur_pos + m_end.end()
          stop_pos = last_end
          break
        if m_next_b is not None:
          stop_pos = cur_pos + m_next_b.start()
          break
        if _is_pem_truncated_end_line(line_text):
          last_end = cur_pos + len(line_text.rstrip(" \t"))
          stop_pos = last_end
          break
        if _is_pem_truncated_cont_line(line_text, saw_body=saw_body):
          s = line_text.strip()
          is_tiny_tail = _is_pem_unpadded_short_token(s)
          p2 = nxt_pos
          nxt_line: str | None = None
          escape_depth = 0
          if is_tiny_tail and not l_hit_quote:
            escape_depth = line_escape_depth
            nxt_line = _bounded_pem_fallback_follower(
                text,
                p2,
                escape_depth=escape_depth,
                allow_plain_quotes=not (
                    p2 > 0 and text[p2 - 1] in ("\u2028", "\u2029")
                ),
            )
          if (
              is_tiny_tail
              and not (
                  text[l_end:nxt_pos].startswith("\r")
                  or "r" in text[l_end:nxt_pos]
                  or _pem_follower_has_cr_boundary(
                      nxt_line, escape_depth=escape_depth
                  )
              )
              and _is_pem_digit_tail_before_text(
                  s, nxt_line, escape_depth=escape_depth
              )
          ):
            stop_pos = cur_pos
            break
          if _PEM_RFC1421_HDR_RE.match(s) is None:
            saw_body = True
          last_end = l_end
          stop_pos = nxt_pos
          if l_hit_quote:
            break
          if is_tiny_tail:
            # Consume optional immediate partial END footer on next non-empty line, then stop.
            while p2 < n:
              l2_end, n2_pos, l2_hq = _scan_pem_fallback_line(text, p2)
              l2_txt = text[p2:l2_end]
              if not l2_txt.strip():
                if l2_hq:
                  break
                p2 = n2_pos
                continue
              if _is_pem_truncated_end_line(l2_txt):
                last_end = p2 + len(l2_txt.rstrip(" \t"))
                stop_pos = last_end
              break
            break
          cur_pos = nxt_pos
          continue
        if not line_text.strip():
          stop_pos = nxt_pos
          if l_hit_quote:
            break
          cur_pos = nxt_pos
          continue
        if not l_hit_quote and _is_pem_b64_safe_peek_candidate(line_text):
          p2 = nxt_pos
          nxt_line: str | None = None
          while p2 < n:
            l2_end, n2_pos, l2_hq = _scan_pem_fallback_line(text, p2)
            cand = text[p2:l2_end]
            if cand.strip():
              nxt_line = cand
              break
            if l2_hq:
              break
            p2 = n2_pos
          if nxt_line is not None and _is_strong_pem_body_or_end(nxt_line):
            saw_body = True
            last_end = l_end
            stop_pos = nxt_pos
            cur_pos = nxt_pos
            continue
        stop_pos = nxt_pos
        break

    out.append(text[emit_idx : m_begin.start()])
    out.append("[REDACTED]")
    emit_idx = last_end
    search_pos = max(last_end, stop_pos)

  if emit_idx == 0:
    return text
  out.append(text[emit_idx:])
  return "".join(out)


def _scrub_text_at_depth(
    text: str,
    *,
    _depth: int = 0,
    _skip_outer_budget: bool = False,
    _allow_truncated_pem: bool = True,
    _cookie_depth: int = 0,
) -> str:
  """Redacts embedded JSON, secret patterns, and KV pairs at bounded depth."""
  if _depth < _MAX_EMBEDDED_JSON_DEPTH and ("{" in text or "[" in text):
    segments = _scrub_embedded_json_segments(
        text,
        _depth=_depth,
        _skip_outer_budget=_skip_outer_budget,
        _cookie_depth=_cookie_depth,
    )
  else:
    segments = [(False, text)]
  parts: list[str] = []
  scrubbed_json_spans: list[tuple[int, int]] = []
  pos = 0
  for is_scrubbed, chunk in segments:
    if not chunk:
      continue
    if is_scrubbed:
      end_pos = pos + len(chunk)
      if scrubbed_json_spans and scrubbed_json_spans[-1][1] == pos:
        scrubbed_json_spans[-1] = (scrubbed_json_spans[-1][0], end_pos)
      else:
        scrubbed_json_spans.append((pos, end_pos))
      parts.append(chunk)
      pos = end_pos
    else:
      scrubbed_chunk = chunk
      # Preserve complete credential spans before any value-scoped fallback can
      # consume only an auth scheme or PEM opener and strand the secret tail.
      if "-----BEGIN" in scrubbed_chunk:
        scrubbed_chunk = _scrub_json_array_pem_spans(scrubbed_chunk)
      if "-----BEGIN" in scrubbed_chunk:
        scrubbed_chunk = _scrub_complete_pem_blocks(scrubbed_chunk)
      if (
          _allow_truncated_pem
          and "-----BEGIN" in scrubbed_chunk
          and _has_safe_surrogate_marker(scrubbed_chunk)
      ):
        scrubbed_chunk = _scrub_truncated_pem_lines_fallback(scrubbed_chunk)
      scrubbed_chunk = _scrub_surrogate_json_property_records(
          scrubbed_chunk,
          depth=_depth,
          cookie_depth=_cookie_depth,
      )
      scrubbed_chunk = _redact_raw_surrogate_credentials(scrubbed_chunk)
      surrogate_view = _surrogate_pair_boundary_scan_view(scrubbed_chunk)
      if surrogate_view is None:
        # Every reserved scan mask occurred in attacker-controlled input.
        # Redact the chunk rather than processing unmasked surrogate labels.
        scrubbed_chunk = "[REDACTED]"
      elif bool(surrogate_view[2]):
        masked_chunk, masked_originals = _redact_masked_surrogate_credentials(
            surrogate_view[0], surrogate_view[1], surrogate_view[2]
        )
        protected_scrubbed = _apply_escaped_json_secret_rules(
            masked_chunk, protected_char=surrogate_view[2]
        )
        if protected_scrubbed is None:
          scrubbed_chunk = "[REDACTED]"
          parts.append(scrubbed_chunk)
          pos += len(scrubbed_chunk)
          continue
        restored = _restore_surrogate_pair_scan_view(
            protected_scrubbed, masked_originals, surrogate_view[2]
        )
        scrubbed_chunk = restored if restored is not None else "[REDACTED]"
      else:
        ordinary_scrubbed = _apply_escaped_json_secret_rules(scrubbed_chunk)
        scrubbed_chunk = (
            ordinary_scrubbed if ordinary_scrubbed is not None else "[REDACTED]"
        )
      if "-----BEGIN" in scrubbed_chunk:
        scrubbed_chunk = _scrub_json_array_pem_spans(scrubbed_chunk)
      if "-----BEGIN" in scrubbed_chunk:
        scrubbed_chunk = _scrub_complete_pem_blocks(scrubbed_chunk)
      parts.append(scrubbed_chunk)
      pos += len(scrubbed_chunk)
  out = "".join(parts)
  out = _scrub_sensitive_kv_in_text(
      out,
      _depth=_depth,
      scrubbed_json_spans=scrubbed_json_spans,
      _cookie_depth=_cookie_depth,
  )
  if (
      _allow_truncated_pem
      and "-----BEGIN" in out
      and _PEM_BEGIN_RE.search(_pem_header_scan_view(out)) is not None
  ):
    out = _scrub_truncated_pem_lines_fallback(out)
  if _depth == 0 and "\\u00" in out:
    decoded_ascii = _unescape_safe_ascii_unicode_escapes(out)
    if decoded_ascii != out:
      rescrubbed = _scrub_sensitive_kv_in_text(
          decoded_ascii, _depth=1, _cookie_depth=_cookie_depth
      )
      if rescrubbed != decoded_ascii:
        return rescrubbed
  return out


def scrub_sensitive_text(text: str) -> str:
  """Redacts credential tokens from raw strings while keeping error codes.

  Embedded JSON objects/arrays up to 131,072 characters
  (``_MAX_EMBEDDED_JSON_SPAN``) are structurally parsed so key/value scrubbing
  and duplicate-key normalization apply; larger containers fall back to
  line-oriented secret/KV redaction within ``_MAX_EMBEDDED_JSON_FAIL_BUDGET``.
  """
  if _NESTED_JSON_BUDGET.get() is None:
    token = _NESTED_JSON_BUDGET.set(
        {"decodes": 0, "flat_decodes": 0, "bytes": 0}
    )
    try:
      return _scrub_text_at_depth(str(text), _depth=0)
    finally:
      _NESTED_JSON_BUDGET.reset(token)
  return _scrub_text_at_depth(str(text), _depth=0)


def _scrub_data_at_depth(
    value: Any,
    *,
    key_name: str = "",
    _depth: int = 0,
    scrub_keys: bool = False,
    _allow_truncated_pem: bool = True,
    _cookie_depth: int = 0,
) -> Any:
  """Key-aware recursive scrubber for dicts, lists, bytes, and strings."""
  is_container = (
      isinstance(value, (Mapping, _JsonDupPairs))
      or (
          isinstance(value, Sequence)
          and not isinstance(value, (str, bytes, bytearray))
      )
      or isinstance(value, (set, frozenset))
  )
  if is_sensitive_key(key_name, is_container=is_container):
    if value is None or isinstance(value, bool):
      if _resolve_safe_count_key_spec(key_name) is not None:
        return value
      return "[REDACTED]"
    if not is_container and (
        _is_numeric_count_scalar(key_name, value)
        or _is_safe_auth_status_scalar(key_name, value)
    ):
      if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
      return value
    if isinstance(value, (bytes, bytearray)):
      text_val = value.decode("utf-8", errors="replace")
      return "[REDACTED]" if text_val.strip() else ""
    if isinstance(value, str):
      return "[REDACTED]" if value.strip() else value
    if isinstance(value, (Mapping, _JsonDupPairs)):
      return "[REDACTED]" if value else {}
    if isinstance(value, (Sequence, set, frozenset)):
      return "[REDACTED]" if value else []
    return "[REDACTED]"
  if isinstance(value, (Mapping, _JsonDupPairs)):
    out_map: dict[str, Any] = {}
    orig_keys: set[str] | None = None
    next_suffix: dict[str, int] = {}
    items_iter = value if isinstance(value, _JsonDupPairs) else value.items()
    for k, v in items_iter:
      orig_k = str(k)
      scrubbed_v = _scrub_data_at_depth(
          v,
          key_name=orig_k,
          _depth=_depth,
          scrub_keys=scrub_keys,
          _cookie_depth=_cookie_depth,
      )
      out_k = (
          _scrub_text_at_depth(
              orig_k, _depth=_depth + 1, _cookie_depth=_cookie_depth
          )
          if scrub_keys and _might_contain_secret_or_kv(orig_k)
          else orig_k
      )
      if out_k in out_map:
        if orig_keys is None:
          if isinstance(value, _JsonDupPairs):
            orig_keys = {str(ek) for ek, _ in value}
          else:
            orig_keys = {str(ek) for ek in value}
        suffix = next_suffix.get(out_k, 2)
        candidate = f"{out_k}#{suffix}"
        while candidate in out_map or candidate in orig_keys:
          suffix += 1
          candidate = f"{out_k}#{suffix}"
        next_suffix[out_k] = suffix + 1
        out_k = candidate
      out_map[out_k] = scrubbed_v
    return out_map
  if isinstance(value, Sequence) and not isinstance(
      value, (str, bytes, bytearray)
  ):
    normalized_items = [
        item.decode("utf-8", errors="replace")
        if isinstance(item, (bytes, bytearray))
        else item
        for item in value
    ]
    source_items = _redact_pem_spans_in_sequence(normalized_items)
    res_list: list[Any] = []
    for item in source_items:
      allow_truncated = not isinstance(item, (str, bytes, bytearray))
      res_list.append(
          _scrub_data_at_depth(
              item,
              key_name=key_name,
              _depth=_depth,
              scrub_keys=scrub_keys,
              _allow_truncated_pem=allow_truncated,
              _cookie_depth=_cookie_depth,
          )
      )
    return _redact_pem_spans_in_sequence(res_list)
  if isinstance(value, (bytes, bytearray)):
    text_val = value.decode("utf-8", errors="replace")
    return _scrub_text_at_depth(
        text_val,
        _depth=_depth,
        _allow_truncated_pem=_allow_truncated_pem,
        _cookie_depth=_cookie_depth,
    )
  if isinstance(value, str):
    return _scrub_text_at_depth(
        value,
        _depth=_depth,
        _allow_truncated_pem=_allow_truncated_pem,
        _cookie_depth=_cookie_depth,
    )
  return value


def scrub_sensitive_data(value: Any, *, key_name: str = "") -> Any:
  """Key-aware recursive scrubber for dicts, lists, bytes, and strings.

  Scalar ``None`` and ``bool`` values under sensitive keys
  (``is_sensitive_key(...)``) are redacted to ``"[REDACTED]"`` to match
  ``scrub_sensitive_text`` cross-size JSON parity, except allowlisted safe
  metric/count keys resolved via ``_resolve_safe_count_key_spec`` (e.g.,
  ``token_count``, ``auth_count``, ``cookie_count``).
  """
  if _NESTED_JSON_BUDGET.get() is None:
    token = _NESTED_JSON_BUDGET.set(
        {"decodes": 0, "flat_decodes": 0, "bytes": 0}
    )
    try:
      return _scrub_data_at_depth(
          value, key_name=key_name, _depth=0, scrub_keys=True
      )
    finally:
      _NESTED_JSON_BUDGET.reset(token)
  return _scrub_data_at_depth(
      value, key_name=key_name, _depth=0, scrub_keys=True
  )


def ensure_owner_only_dir(dir_path: Path) -> None:
  """Creates missing directory hierarchy with 0700 without chmodding callers."""
  dir_path.mkdir(mode=0o700, parents=True, exist_ok=True)


def write_owner_only_text(output_path: Path, content: str) -> None:
  """Writes text atomically via a pre-0600 temp file without altering caller dir."""
  ensure_owner_only_dir(output_path.parent)
  fd, tmp_name = tempfile.mkstemp(
      prefix=f".{output_path.name}.",
      suffix=".tmp",
      dir=str(output_path.parent),
  )
  try:
    os.chmod(tmp_name, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
      handle.write(content)
    os.chmod(tmp_name, 0o600)
    os.replace(tmp_name, output_path)
    os.chmod(output_path, 0o600)
  except Exception:
    if os.path.exists(tmp_name):
      os.unlink(tmp_name)
    raise


# Step 2: Critical error markers captured before boilerplate stripping/clamping.
_CRITICAL_ERROR_MARKERS_RE = re.compile(
    r"(?:\b|(?<=\\[nr]))(?:"
    r"CARD_EXPIRED|DEADLINE_EXCEEDED|PERMISSION_DENIED|"
    r"SHIPMENT_ALREADY_DISPATCHED|AUDIT_SYNC_WARNING|CHECKSUM_MISMATCH|"
    r"ORDER_NOT_FOUND|INVALID_AMOUNT|"
    r"[A-Z][A-Z0-9]{1,20}(?:_[A-Z0-9]{2,20})*"
    r"_(?:ERROR|EXPIRED|EXCEEDED|DENIED|FAILED|DISPATCHED|TIMEOUT|"
    r"MISMATCH|WARNING|REJECTED)"
    r")\b"
)

# Step 3: HTML, base64, hex dump, UUID, and stack trace strippers.
_HTML_BLOCK_RE = re.compile(
    r"<(script|style)\b[^>]*>[\s\S]*?</\1>", re.IGNORECASE
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*?)?/?>")

_DATA_URI_B64_RE = re.compile(
    r"data:[A-Za-z0-9/+.-]+;base64,[A-Za-z0-9+/=]{24,}"
)
_BARE_B64_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])[A-Za-z0-9+/]{64,}={0,2}(?![A-Za-z0-9_/-])"
)
_HEX_DUMP_SEQ_RE = re.compile(
    r"(?:\b[0-9a-fA-F]{2}\b[\s:,-]+){8,}\b[0-9a-fA-F]{2}\b"
)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
_LONG_HEX_RE = re.compile(
    r"(?<![A-Za-z0-9_-])[0-9a-fA-F]{16,}(?![A-Za-z0-9_-])"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PY_STACK_RE = re.compile(r'(?:File\s+"[^"]+",\s+line\s+\d+,\s+in\s+\S+\s*)+')
_JAVA_STACK_RE = re.compile(r"(?:\bat\s+[\w.$]+\([^)]*\)\s*){2,}")

# Step 4: Compact embedded JSON boilerplate while keeping URLs/timestamps/underscores.
_JSON_SIMPLE_QUOTED_RE = re.compile(r"""["']([A-Za-z0-9_./@-]+)["']""")
_JSON_KEY_COLON_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:\s+(?!//)")
_JSON_BRACES_RE = re.compile(r"[{}\[\]]+")
_MULTI_PUNCT_RE = re.compile(r"[,;]{2,}")
_WS_RE = re.compile(r"\s+")

_PRIORITY_TAIL_KEYS = frozenset(
    {"error", "error_code", "message", "status", "tail_code", "ok"}
)


def estimate_tokens(text: str) -> int:
  """Deterministic token estimate (~4 ASCII chars per token)."""
  if not text:
    return 0
  return max(1, (len(text) + 3) // 4)


def _to_ascii_single_line(text: str) -> str:
  """Folds smart punctuation and collapses newlines/spaces to single ASCII."""
  folded = (
      str(text)
      .replace("\u2212", "-")
      .replace("\u2013", "--")
      .replace("\u2014", "--")
      .replace("\u00a0", " ")
      .replace("\u2018", "'")
      .replace("\u2019", "'")
      .replace("\u201c", '"')
      .replace("\u201d", '"')
  )
  ascii_only = "".join(ch if ord(ch) < 128 else "?" for ch in folded)
  return _WS_RE.sub(" ", ascii_only).strip()


def _redact_secrets_first(text: str) -> str:
  return scrub_sensitive_text(text)


def _iter_valid_critical_error_markers(
    text: str, start: int = 0, end: int | None = None
):
  """Yields critical error matches, skipping even-backslash \\n/\\r prefixes."""
  stop = len(text) if end is None else end
  for match in _CRITICAL_ERROR_MARKERS_RE.finditer(text, start, stop):
    pos = match.start()
    if (
        pos >= 2
        and text[pos - 2] == "\\"
        and text[pos - 1] in ("n", "r")
        and _count_backslashes_ending_at(text, pos - 2) % 2 == 0
    ):
      continue
    yield match


def _search_valid_critical_error_marker(
    text: str, start: int, end: int
) -> re.Match[str] | None:
  """Returns the first valid critical error match in ``text[start:end]``."""
  for match in _iter_valid_critical_error_markers(text, start, end):
    return match
  return None


def _extract_error_markers(text: str) -> list[str]:
  seen: set[str] = set()
  ordered: list[str] = []
  for match in _iter_valid_critical_error_markers(text):
    token = match.group(0)
    if token not in seen:
      seen.add(token)
      ordered.append(token)
  return ordered


def _strip_boilerplate(text: str) -> str:
  """Strips HTML, hex dumps, base64, UUIDs, and redundant JSON punctuation."""
  out = _redact_secrets_first(text)
  out = _HTML_BLOCK_RE.sub(" ", out)
  out = _HTML_COMMENT_RE.sub(" ", out)
  if "<" in out and ">" in out:
    out = _HTML_TAG_RE.sub(" ", out)
  out = html.unescape(out)

  out = _DATA_URI_B64_RE.sub("[b64]", out)
  out = _BARE_B64_RE.sub("[b64]", out)
  out = _PY_STACK_RE.sub(" [stack] ", out)
  out = _JAVA_STACK_RE.sub(" [stack] ", out)
  out = _HEX_DUMP_SEQ_RE.sub("[hex]", out)
  out = _HEX_ADDR_RE.sub("[hex]", out)
  out = _LONG_HEX_RE.sub("[hex]", out)
  out = _UUID_RE.sub("[uuid]", out)

  # Shield bracketed placeholders before stripping JSON braces/brackets.
  shields = {
      "[REDACTED]": "__SHIELD_REDACTED__",
      "[b64]": "__SHIELD_B64__",
      "[hex]": "__SHIELD_HEX__",
      "[uuid]": "__SHIELD_UUID__",
      "[stack]": "__SHIELD_STACK__",
  }
  for src, token in shields.items():
    out = out.replace(src, token)

  out = _JSON_SIMPLE_QUOTED_RE.sub(r"\1", out)
  out = _JSON_KEY_COLON_RE.sub(r"\1=", out)
  out = _JSON_BRACES_RE.sub(" ", out)
  out = _MULTI_PUNCT_RE.sub(",", out)

  for src, token in shields.items():
    out = out.replace(token, src)

  return _to_ascii_single_line(out)


def _flatten_structured_value(
    val: Any, *, depth: int = 0, key_name: str = ""
) -> str:
  """Flattens dicts/lists into compact k=v text with key-aware redaction."""
  val = scrub_sensitive_data(val, key_name=key_name)
  if isinstance(val, Mapping):
    if depth >= 4:
      return _strip_boilerplate(json.dumps(val, separators=(",", ":")))
    normal_items: list[tuple[str, Any]] = []
    tail_items: list[tuple[str, Any]] = []
    for key in sorted(val.keys(), key=str):
      key_str = str(key)
      if key_str in _PRIORITY_TAIL_KEYS:
        tail_items.append((key_str, val[key]))
      else:
        normal_items.append((key_str, val[key]))
    ordered = normal_items + tail_items
    parts = [
        f"{k}={_flatten_structured_value(v, depth=depth + 1, key_name=k)}"
        for k, v in ordered
    ]
    return " ".join(parts)
  if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)):
    items = list(val)
    if len(items) > 4:
      head = [
          _flatten_structured_value(x, depth=depth + 1, key_name=key_name)
          for x in items[:2]
      ]
      tail = _flatten_structured_value(
          items[-1], depth=depth + 1, key_name=key_name
      )
      return " ".join(head + [f"...[{len(items) - 3}_more]...", tail])
    return " ".join(
        _flatten_structured_value(x, depth=depth + 1, key_name=key_name)
        for x in items
    )
  if isinstance(val, (bytes, bytearray)):
    val = val.decode("utf-8", errors="replace")
  if (
      is_sensitive_key(key_name)
      and str(val).strip()
      and not (
          _is_numeric_count_scalar(key_name, val)
          or _is_safe_auth_status_scalar(key_name, val)
      )
  ):
    return "[REDACTED]"
  return _strip_boilerplate(str(val))


def _head_tail_clamp(
    text: str,
    *,
    max_len: int,
    head_len: int,
    tail_len: int,
    required_markers: Sequence[str] = (),
) -> str:
  """Clamps long text with head+tail preservation and error-marker pinning."""
  if len(text) <= max_len:
    return text
  sep = " ...[truncated]... "
  avail = max(16, max_len - len(sep))
  h = min(head_len, max(8, avail // 2))
  t = min(tail_len, max(8, avail - h))
  head = text[:h].rstrip()
  tail = text[-t:].lstrip()
  combined = f"{head}{sep}{tail}"

  missing = [m for m in required_markers if m and m not in combined]
  if missing:
    pin = " " + " ".join(missing)
    if len(pin) < avail:
      rem = max(8, avail - len(pin))
      h2 = max(8, min(h, rem // 2))
      t2 = max(0, rem - h2)
      tail_part = text[-t2:].lstrip() if t2 > 0 else ""
      combined = f"{text[:h2].rstrip()}{sep}{tail_part}{pin}"
  return combined[:max_len]


def extract_s1_raw_trace(trace_obj: Mapping[str, Any]) -> str:
  """S1: Canonical compact JSON of full AgentData trace (includes agents)."""
  if not isinstance(trace_obj, Mapping):
    return "{}"
  return json.dumps(trace_obj, separators=(",", ":"), ensure_ascii=False)


def extract_s2_subfields(trace_obj: Mapping[str, Any]) -> str:
  """S2: Drops trace['agents'] and extracts turn events verbatim."""
  if not isinstance(trace_obj, Mapping):
    return ""
  turns = trace_obj.get("turns")
  if not isinstance(turns, Sequence) or isinstance(turns, (str, bytes)):
    return ""
  lines: list[str] = []
  for turn in turns:
    if not isinstance(turn, Mapping):
      continue
    events = turn.get("events")
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
      continue
    for event in events:
      if not isinstance(event, Mapping):
        continue
      ev_time = str(event.get("event_time") or "")
      author = str(event.get("author") or "unknown")
      prefix = f"[{ev_time}] {author} " if ev_time else f"{author} "
      content = event.get("content")
      if not isinstance(content, Mapping):
        if event:
          lines.append(
              prefix
              + json.dumps(event, separators=(",", ":"), ensure_ascii=False)
          )
        continue
      role = str(content.get("role") or "")
      parts = content.get("parts")
      if not isinstance(parts, Sequence) or isinstance(parts, (str, bytes)):
        continue
      for part in parts:
        if not isinstance(part, Mapping):
          continue
        if part.get("text") is not None:
          label = "USER" if role == "user" or author == "user" else "AGENT"
          lines.append(f"{prefix}{label}: {part['text']}")
        elif isinstance(part.get("function_call"), Mapping):
          fc = part["function_call"]
          args_json = json.dumps(
              fc.get("args") or {}, separators=(",", ":"), ensure_ascii=False
          )
          lines.append(f"{prefix}TOOL_CALL: {fc.get('name', '')}({args_json})")
        elif isinstance(part.get("function_response"), Mapping):
          fr = part["function_response"]
          resp_json = json.dumps(
              fr.get("response") or {},
              separators=(",", ":"),
              ensure_ascii=False,
          )
          lines.append(f"{prefix}TOOL_RES: {fr.get('name', '')} -> {resp_json}")
  return "\n".join(lines)


def _infer_metrics_from_trace(
    trace_obj: Mapping[str, Any],
    metrics: Mapping[str, Any] | None,
) -> dict[str, Any]:
  """Resolves [OUTCOME: ...] metadata from explicit metrics or trace fallback."""
  m = dict(metrics) if isinstance(metrics, Mapping) else {}
  root_agent = str(m.get("root_agent") or "").strip()
  if not root_agent and isinstance(trace_obj.get("agents"), Mapping):
    agents = trace_obj["agents"]
    if agents:
      root_agent = str(next(iter(agents.keys())))

  tool_calls = 0
  tool_errors = 0
  has_error = bool(m.get("has_error", False))
  consecutive = 0
  max_consecutive = 0
  prev_sig: tuple[str, str] | None = None

  turns = trace_obj.get("turns") if isinstance(trace_obj, Mapping) else None
  if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)):
    for turn in turns:
      if not isinstance(turn, Mapping):
        continue
      for ev in turn.get("events") or []:
        if not isinstance(ev, Mapping):
          continue
        author = str(ev.get("author") or "")
        if not root_agent and author and author != "user":
          root_agent = author
        content = ev.get("content")
        if not isinstance(content, Mapping):
          continue
        for part in content.get("parts") or []:
          if not isinstance(part, Mapping):
            continue
          if isinstance(part.get("function_call"), Mapping):
            fc = part["function_call"]
            tool_calls += 1
            sig = (
                str(fc.get("name") or ""),
                json.dumps(fc.get("args") or {}, sort_keys=True),
            )
            if sig == prev_sig:
              consecutive += 1
            else:
              prev_sig = sig
              consecutive = 1
            if consecutive > max_consecutive:
              max_consecutive = consecutive
          elif isinstance(part.get("function_response"), Mapping):
            fr = part["function_response"]
            resp = fr.get("response")
            if isinstance(resp, Mapping) and (
                resp.get("ok") is False
                or bool(resp.get("error_code"))
                or bool(resp.get("error"))
            ):
              tool_errors += 1
              has_error = True

  if m.get("tool_call_count") is not None:
    tool_calls = int(m["tool_call_count"])
  if m.get("tool_error_count") is not None:
    tool_errors = int(m["tool_error_count"])
  if "has_tool_loop" in m:
    has_loop = bool(m["has_tool_loop"])
  else:
    has_loop = max_consecutive >= 3
  if tool_errors > 0 or bool(str(m.get("error_summary") or "").strip()):
    has_error = True
  latency_ms = int(m.get("turn_latency_ms") or 0)
  return {
      "root_agent": _to_ascii_single_line(root_agent or "customer_ops_agent"),
      "has_error": has_error,
      "tool_calls": tool_calls,
      "tool_errors": tool_errors,
      "loop": has_loop,
      "latency_ms": latency_ms,
  }


def extract_s3_outcome_first(
    trace_obj: Mapping[str, Any],
    *,
    metrics: Mapping[str, Any] | None = None,
    max_chars: int = DEFAULT_S3_MAX_CHARS,
) -> str:
  """S3: Outcome-first deterministic extraction bounded under max_chars.

  Drops system prompt and tool schema boilerplate, redacts credentials first,
  strips HTML/hex/base64/stack dumps, collapses retry loops, preserves
  trailing error codes, and keeps single-line ASCII labels (`USER:`,
  `TOOL_CALL:`, `TOOL_RES:`, `AGENT:`).
  """
  if not isinstance(trace_obj, Mapping):
    trace_obj = {}
  meta = _infer_metrics_from_trace(trace_obj, metrics)
  outcome_header = (
      f"[OUTCOME: root_agent={meta['root_agent']} "
      f"has_error={meta['has_error']} tool_calls={meta['tool_calls']} "
      f"tool_errors={meta['tool_errors']} loop={meta['loop']} "
      f"latency_ms={meta['latency_ms']}]"
  )

  all_markers: list[str] = []
  seen_markers: set[str] = set()

  def _record_markers(raw_text: str) -> list[str]:
    found = _extract_error_markers(raw_text)
    for tok in found:
      if tok not in seen_markers:
        seen_markers.add(tok)
        all_markers.append(tok)
    return found

  error_summary = str((metrics or {}).get("error_summary") or "").strip()
  if error_summary:
    _record_markers(_redact_secrets_first(error_summary))

  user_lines: list[str] = []
  agent_lines: list[str] = []
  middle_items: list[tuple[str, str]] = []

  turns = trace_obj.get("turns")
  if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)):
    for turn in turns:
      if not isinstance(turn, Mapping):
        continue
      for event in turn.get("events") or []:
        if not isinstance(event, Mapping):
          continue
        author = str(event.get("author") or "")
        content = event.get("content")
        if not isinstance(content, Mapping):
          continue
        role = str(content.get("role") or "")
        for part in content.get("parts") or []:
          if not isinstance(part, Mapping):
            continue
          if part.get("thought") is True:
            continue
          if "inline_data" in part and isinstance(part["inline_data"], Mapping):
            mime = str(part["inline_data"].get("mime_type") or "binary")
            middle_items.append(("TEXT", f"[inline_data:{mime}]"))
            continue
          if part.get("text") is not None:
            raw_txt = _redact_secrets_first(str(part["text"]))
            markers = _record_markers(raw_txt)
            clean_txt = _strip_boilerplate(raw_txt)
            if not clean_txt:
              continue
            is_user = role == "user" or author == "user"
            if is_user:
              clamped = _head_tail_clamp(
                  clean_txt,
                  max_len=320,
                  head_len=160,
                  tail_len=130,
                  required_markers=markers,
              )
              user_lines.append(f"USER: {clamped}")
            else:
              clamped = _head_tail_clamp(
                  clean_txt,
                  max_len=400,
                  head_len=200,
                  tail_len=170,
                  required_markers=markers,
              )
              agent_lines.append(f"AGENT: {clamped}")
          elif isinstance(part.get("function_call"), Mapping):
            fc = part["function_call"]
            tname = _to_ascii_single_line(str(fc.get("name") or "tool"))
            safe_args = scrub_sensitive_data(fc.get("args") or {})
            raw_args = json.dumps(safe_args, sort_keys=True)
            markers = _record_markers(scrub_sensitive_text(raw_args))
            flat_args = _flatten_structured_value(safe_args)
            clamped_args = _head_tail_clamp(
                flat_args,
                max_len=240,
                head_len=110,
                tail_len=105,
                required_markers=markers,
            )
            call_line = f"TOOL_CALL: {tname}({clamped_args})"
            middle_items.append((f"CALL:{call_line}", call_line))
          elif isinstance(part.get("function_response"), Mapping):
            fr = part["function_response"]
            tname = _to_ascii_single_line(str(fr.get("name") or "tool"))
            resp_obj = scrub_sensitive_data(fr.get("response") or {})
            raw_resp = (
                json.dumps(resp_obj, sort_keys=True)
                if isinstance(resp_obj, (Mapping, list))
                else str(resp_obj)
            )
            markers = _record_markers(scrub_sensitive_text(raw_resp))
            flat_resp = _flatten_structured_value(resp_obj)
            clamped_resp = _head_tail_clamp(
                flat_resp,
                max_len=360,
                head_len=140,
                tail_len=180,
                required_markers=markers,
            )
            res_line = f"TOOL_RES: {tname} -> {clamped_resp}"
            middle_items.append((f"RES:{res_line}", res_line))

  # Collapse consecutive identical (TOOL_CALL, TOOL_RES) or single calls.
  collapsed_middle: list[str] = []
  idx = 0
  n_mid = len(middle_items)
  while idx < n_mid:
    if (
        idx + 1 < n_mid
        and middle_items[idx][0].startswith("CALL:")
        and middle_items[idx + 1][0].startswith("RES:")
    ):
      pair_sig = (middle_items[idx][1], middle_items[idx + 1][1])
      repeat = 1
      cursor = idx + 2
      while (
          cursor + 1 < n_mid
          and middle_items[cursor][1] == pair_sig[0]
          and middle_items[cursor + 1][1] == pair_sig[1]
      ):
        repeat += 1
        cursor += 2
      if repeat >= 2:
        collapsed_middle.append(f"{pair_sig[0]} [x{repeat}]")
        collapsed_middle.append(pair_sig[1])
      else:
        collapsed_middle.append(pair_sig[0])
        collapsed_middle.append(pair_sig[1])
      idx = cursor
    else:
      repeat = 1
      sig = middle_items[idx][1]
      cursor = idx + 1
      while cursor < n_mid and middle_items[cursor][1] == sig:
        repeat += 1
        cursor += 1
      if repeat >= 2:
        collapsed_middle.append(f"{sig} [x{repeat}]")
      else:
        collapsed_middle.append(sig)
      idx = cursor

  # 3-Zone max_chars budgeting: Zone 1 (Outcome + first User), Zone 3 (final Agent),
  # Zone 2 (Middle tool calls/results).
  zone1 = [outcome_header]
  if user_lines:
    zone1.append(user_lines[0])
  zone3: list[str] = []
  if agent_lines:
    zone3.append(agent_lines[-1])

  def _assemble(mid: Sequence[str], footer: str = "") -> str:
    parts = list(zone1) + list(mid) + list(zone3)
    if footer:
      parts.append(footer)
    return "\n".join(parts)

  candidate = _assemble(collapsed_middle)
  missing_in_outer = [m for m in all_markers if m not in candidate]
  footer_line = (
      f"[ERRORS: {' '.join(missing_in_outer)}]" if missing_in_outer else ""
  )
  candidate = _assemble(collapsed_middle, footer_line)

  if len(candidate) <= max_chars:
    return candidate

  # Fit middle lines inside remaining budget, preferring final tool outcomes.
  zone1_str = "\n".join(zone1)
  zone3_str = "\n".join(zone3)
  outer_overhead = len(zone1_str) + len(zone3_str) + 4
  if all_markers:
    # Reserve space for [ERRORS: ...] if middle lines get dropped.
    potential_footer = f"[ERRORS: {' '.join(all_markers)}]"
    outer_overhead += len(potential_footer) + 1

  mid_budget = max(0, max_chars - outer_overhead)
  kept_head: list[str] = []
  kept_tail: list[str] = []
  if mid_budget > 40 and collapsed_middle:
    left = 0
    right = len(collapsed_middle) - 1
    used = 0
    take_tail_first = True
    while left <= right:
      omit_notice = f"... [{right - left + 1} events omitted] ..."
      if take_tail_first:
        item = collapsed_middle[right]
        cost = len(item) + 1
        if used + cost + len(omit_notice) + 2 <= mid_budget:
          kept_tail.append(item)
          used += cost
          right -= 1
          take_tail_first = False
          continue
      else:
        item = collapsed_middle[left]
        cost = len(item) + 1
        if used + cost + len(omit_notice) + 2 <= mid_budget:
          kept_head.append(item)
          used += cost
          left += 1
          take_tail_first = True
          continue
      break
    kept_tail.reverse()
    omitted_count = right - left + 1
    if omitted_count > 0:
      mid_lines = (
          kept_head + [f"... [{omitted_count} events omitted] ..."] + kept_tail
      )
    else:
      mid_lines = kept_head + kept_tail
  else:
    mid_lines = []

  pre_footer = _assemble(mid_lines)
  missing = [m for m in all_markers if m not in pre_footer]
  footer = f"[ERRORS: {' '.join(missing)}]" if missing else ""
  final = _assemble(mid_lines, footer)

  if len(final) > max_chars:
    # Drop middle completely, then clamp USER/AGENT while pinning header+errors.
    pre_footer = _assemble([])
    missing = [m for m in all_markers if m not in pre_footer]
    footer = f"[ERRORS: {' '.join(missing)}]" if missing else ""
    final = _assemble([], footer)
    if len(final) > max_chars:
      # Shrink USER or AGENT lines while retaining outcome_header and footer.
      tail_pin = footer if footer else ""
      header_only = outcome_header
      budget = max(0, max_chars - len(header_only) - len(tail_pin) - 2)
      compact_parts = [header_only]
      if agent_lines and budget > 16:
        compact_parts.append(agent_lines[-1][:budget].rstrip())
      if tail_pin:
        compact_parts.append(tail_pin)
      final = "\n".join(compact_parts)[:max_chars]
  return final


def compute_ablation_metrics(
    trace_obj: Mapping[str, Any],
    metrics: Mapping[str, Any] | None = None,
    *,
    max_chars: int = DEFAULT_S3_MAX_CHARS,
) -> dict[str, Any]:
  """Computes S1/S2/S3 byte, token, and 2048-token cap flags for one turn."""
  s1 = extract_s1_raw_trace(trace_obj)
  s2 = extract_s2_subfields(trace_obj)
  s3 = extract_s3_outcome_first(trace_obj, metrics=metrics, max_chars=max_chars)

  s1_tok = estimate_tokens(s1)
  s2_tok = estimate_tokens(s2)
  s3_tok = estimate_tokens(s3)
  return {
      "s1_bytes": len(s1.encode("utf-8")),
      "s1_tokens_est": s1_tok,
      "s1_exceeds_2048": s1_tok > _EMBED_TOKEN_LIMIT,
      "s2_bytes": len(s2.encode("utf-8")),
      "s2_tokens_est": s2_tok,
      "s2_exceeds_2048": s2_tok > _EMBED_TOKEN_LIMIT,
      "s3_bytes": len(s3.encode("utf-8")),
      "s3_tokens_est": s3_tok,
      "s3_exceeds_2048": s3_tok > _EMBED_TOKEN_LIMIT,
      "s3_text": s3,
  }


def summarize_ablation(
    turn_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
  """Aggregates S1/S2/S3 byte/token metrics across executed eval_turns rows."""
  count = len(turn_rows)
  if count == 0:
    return {
        "turn_count": 0,
        "s1_avg_bytes": 0,
        "s1_avg_tokens": 0,
        "s1_over_2048_count": 0,
        "s2_avg_bytes": 0,
        "s2_avg_tokens": 0,
        "s2_over_2048_count": 0,
        "s3_avg_bytes": 0,
        "s3_avg_tokens": 0,
        "s3_over_2048_count": 0,
        "ingest_llm_cost_usd": 0.0,
    }

  ablations = [dict(r.get("ablation") or {}) for r in turn_rows]
  return {
      "turn_count": count,
      "s1_avg_bytes": round(
          sum(int(a.get("s1_bytes") or 0) for a in ablations) / count
      ),
      "s1_avg_tokens": round(
          sum(int(a.get("s1_tokens_est") or 0) for a in ablations) / count
      ),
      "s1_over_2048_count": sum(
          1 for a in ablations if bool(a.get("s1_exceeds_2048"))
      ),
      "s2_avg_bytes": round(
          sum(int(a.get("s2_bytes") or 0) for a in ablations) / count
      ),
      "s2_avg_tokens": round(
          sum(int(a.get("s2_tokens_est") or 0) for a in ablations) / count
      ),
      "s2_over_2048_count": sum(
          1 for a in ablations if bool(a.get("s2_exceeds_2048"))
      ),
      "s3_avg_bytes": round(
          sum(int(a.get("s3_bytes") or 0) for a in ablations) / count
      ),
      "s3_avg_tokens": round(
          sum(int(a.get("s3_tokens_est") or 0) for a in ablations) / count
      ),
      "s3_over_2048_count": sum(
          1 for a in ablations if bool(a.get("s3_exceeds_2048"))
      ),
      "ingest_llm_cost_usd": 0.0,
  }
