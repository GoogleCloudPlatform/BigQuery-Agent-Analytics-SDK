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

"""Hermetic unit tests for Slice 1: trajectory extractor, tools, scenarios, and runner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import importlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import types
from types import SimpleNamespace
import unicodedata
import unittest
from unittest import mock

import pytest

DEMO_DIR = Path(__file__).resolve().parents[1]
if str(DEMO_DIR) not in sys.path:
  sys.path.insert(0, str(DEMO_DIR))


def _timed_scrub_median_sec(
    fn: Callable[[str], str],
    payload: str,
    *,
    trials: int = 3,
) -> tuple[str, float]:
  """Warms up and measures median elapsed seconds across ``trials`` calls."""
  import time  # noqa: PLC0415

  out = fn(payload)
  times: list[float] = []
  for _ in range(trials):
    t0 = time.process_time()
    out = fn(payload)
    times.append(time.process_time() - t0)
  return out, sorted(times)[len(times) // 2]


def _pem_all_path_outputs(module: types.ModuleType, elems: list[str]) -> dict:
  """Returns one PEM value scrubbed through all 13 representation paths."""
  scrub_data = module.scrub_sensitive_data
  scrub_text = module.scrub_sensitive_text
  value = "\n".join(elems)
  rows = ["safe log row " + ("x" * 200) for _ in range(700)]
  object_padding = "x" * 140_000
  member_padding = "x" * 525_312

  def escape_json(text: str, *, ensure_ascii: bool = True) -> str:
    return json.dumps(text, ensure_ascii=ensure_ascii)[1:-1]

  large_array = json.loads(scrub_text(json.dumps(rows + elems)))
  escaped_array_raw = escape_json(json.dumps(rows + elems))
  escaped_array = json.loads(
      json.loads('"' + scrub_text(escaped_array_raw) + '"')
  )
  return {
      "data": "\n".join(scrub_data(elems)),
      "small_array": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
      "small_array_utf8": "\n".join(
          json.loads(scrub_text(json.dumps(elems, ensure_ascii=False)))
      ),
      "large_array": "\n".join(large_array[len(rows) :]),
      "escaped_large_array": "\n".join(escaped_array[len(rows) :]),
      "plaintext": scrub_text(value),
      "small_object": json.loads(scrub_text(json.dumps({"msg": value})))["msg"],
      "large_object": json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"],
      "direct_525k": scrub_text(member_padding + "\n" + value),
      "large_member_525k": json.loads(
          scrub_text(json.dumps({"msg": member_padding + "\n" + value}))
      )["msg"],
      "large_member_525k_utf8": json.loads(
          scrub_text(
              json.dumps(
                  {"msg": member_padding + "\n" + value},
                  ensure_ascii=False,
              )
          )
      )["msg"],
      "unclosed_json": scrub_text('{"msg": "' + escape_json(value)),
      "double_escaped": scrub_text(
          escape_json(escape_json(value)) + r"\",\"ok\":true}"
      ),
  }


def _raw_text_path_outputs(module: types.ModuleType, value: str) -> dict:
  """Returns one raw value scrubbed through the review's seven paths."""
  scrub_data = module.scrub_sensitive_data
  scrub_text = module.scrub_sensitive_text
  object_padding = "x" * 140_000
  member_padding = "x" * 525_312
  return {
      "plaintext": scrub_text(value),
      "data_string": scrub_data(value),
      "small_object": json.loads(scrub_text(json.dumps({"msg": value})))["msg"],
      "large_object": json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"],
      "direct_525k": scrub_text(member_padding + "\n" + value),
      "large_member_525k": json.loads(
          scrub_text(json.dumps({"msg": member_padding + "\n" + value}))
      )["msg"],
      "utf8_object": json.loads(
          scrub_text(json.dumps({"msg": value}, ensure_ascii=False))
      )["msg"],
  }


def _make_bloated_trace(*, tail_error: str = "CARD_EXPIRED") -> dict:
  """Builds a realistic AgentData trace with ~7 KB system prompt + >25 KB payload."""
  long_instruction = ("Enterprise Customer Operations Policy. " * 220).strip()
  html_rows = "".join(
      f"<div class='audit-row' data-idx='{i}'><span>2026-11-24T00:00:{i%60:02d}Z</span>"
      f"<span>0x{i:016x}{'deadbeef'*4}</span></div>"
      for i in range(180)
  )
  bloated_payload = {
      "audit_html": f"<html><body>{html_rows}</body></html>",
      "hex_trace": "0x" + ("abcd1234" * 400),
      "auth_debug": "Authorization: Bearer tok_secret_value_12345",
      "api_key": "AIza" + "SyTestSampleKey000111222333",
      "status": "FAILED",
      "error_code": tail_error,
      "message": f"Terminal downstream rejection: {tail_error}",
  }
  return {
      "agents": {
          "customer_ops_agent": {
              "agent_id": "customer_ops_agent",
              "instruction": long_instruction,
              "description": "Enterprise billing, refund, and order assistant.",
              "sub_agents": [],
              "tools": [
                  {
                      "function_declarations": [
                          {
                              "name": "lookup_order",
                              "description": "Fetch order metadata " * 15,
                              "parameters_json_schema": {
                                  "type": "object",
                                  "properties": {
                                      "order_id": {"type": "string"}
                                  },
                              },
                          },
                          {
                              "name": "issue_refund",
                              "description": "Issue customer refund " * 15,
                              "parameters_json_schema": {
                                  "type": "object",
                                  "properties": {
                                      "order_id": {"type": "string"},
                                      "reason": {"type": "string"},
                                      "amount_usd": {"type": "number"},
                                  },
                              },
                          },
                      ]
                  }
              ],
          }
      },
      "turns": [
          {
              "turn_index": 0,
              "turn_id": "inv_bloated_01",
              "events": [
                  {
                      "author": "user",
                      "content": {
                          "role": "user",
                          "parts": [
                              {
                                  "text": (
                                      "Please export the audit log and issue refund"
                                      " for ORD-8841."
                                  )
                              }
                          ],
                      },
                      "event_time": "2026-11-24T00:10:01.000000Z",
                  },
                  {
                      "author": "customer_ops_agent",
                      "content": {
                          "role": "model",
                          "parts": [
                              {
                                  "function_call": {
                                      "name": "export_audit_blob",
                                      "args": {"account_id": "acct-8841"},
                                  }
                              }
                          ],
                      },
                      "event_time": "2026-11-24T00:10:02.000000Z",
                  },
                  {
                      "author": "customer_ops_agent",
                      "content": {
                          "role": "user",
                          "parts": [
                              {
                                  "function_response": {
                                      "name": "export_audit_blob",
                                      "response": bloated_payload,
                                  }
                              }
                          ],
                      },
                      "event_time": "2026-11-24T00:10:03.000000Z",
                  },
                  {
                      "author": "customer_ops_agent",
                      "content": {
                          "role": "model",
                          "parts": [
                              {
                                  "text": (
                                      f"Refund check finished with terminal code"
                                      f" {tail_error}."
                                  )
                              }
                          ],
                      },
                      "event_time": "2026-11-24T00:10:04.000000Z",
                  },
              ],
          }
      ],
  }


def _round_13_large_log_payload(message: str) -> str:
  """Builds the reviewer's 2,100-row fallback fixture."""
  rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2099)]
  rows.append(json.dumps({"msg": message}))
  return json.dumps({"log": "\n".join(rows)})


def test_round_13_auth_scheme_line_break_redacts_next_secret_value() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  labels = (
      "Password",
      "access_token",
      "client_secret",
      "session_token",
      "auth_token",
      "secret_key",
      "x-api-key",
      "aws_secret_access_key",
  )
  for prefix in ("", "🔐 ", "🔑 "):
    for scheme in ("Basic", "Bearer"):
      for label in labels:
        marker = f"R13SchemeCanary{scheme}{label}"
        message = f"{prefix}Auth scheme: {scheme}\n{label}: {marker}"
        raw = _round_13_large_log_payload(message)
        trace = {
            "turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]
        }
        outputs = {
            "text": te_mod.scrub_sensitive_text(raw),
            "data": te_mod.scrub_sensitive_data(raw),
            "s3": te_mod.extract_s3_outcome_first(trace),
        }
        for path, output in outputs.items():
          assert marker not in output, (prefix, scheme, label, path)


@pytest.mark.parametrize(
    "prefix",
    (
        "🔐 Request headers\nAuthorization: Bearer\r\nX-Api-Key: ",
        "🔐 Auth scheme: Basic\nPassword is ",
        "API key 🔑: ",
    ),
)
def test_round_15_large_log_cross_line_and_spaced_label_redacts(
    prefix: str,
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "R15LargeLogCanary739X"
  raw = _round_13_large_log_payload(prefix + marker)
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  outputs = {
      "text": te_mod.scrub_sensitive_text(raw),
      "data": te_mod.scrub_sensitive_data(raw),
      "s3": te_mod.extract_s3_outcome_first(trace),
  }
  for path, output in outputs.items():
    assert marker not in output, (prefix, path)


def test_round_15_large_log_numeric_metric_keeps_following_error() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  rows = [json.dumps({"step": i}) for i in range(32)]
  rows.extend(
      (
          json.dumps({"msg": "📊 token_count: 1500"}),
          json.dumps({"error": "CARD_EXPIRED"}),
      )
  )
  raw = "\n".join(rows)
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  outputs = {
      "text": te_mod.scrub_sensitive_text(raw),
      "data": te_mod.scrub_sensitive_data(raw),
      "s3": te_mod.extract_s3_outcome_first(trace),
  }
  for path, output in outputs.items():
    assert "CARD_EXPIRED" in output, path


def test_round_15_scheme_credentials_need_structural_label_evidence() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  cases = (
      ("Authorization: Basic dXNlcjpwd2QxMjM=", "dXNlcjpwd2QxMjM="),
      ("sent Bearer xAuth9mQr7Lk2= upstream", "xAuth9mQr7Lk2="),
      ("Bearer abcSecret1xyz: 401 Unauthorized", "abcSecret1xyz"),
  )
  for value, credential in cases:
    for path, output in _raw_text_path_outputs(te_mod, value).items():
      assert credential not in output, (value, path)


@pytest.mark.parametrize(
    ("value", "credential"),
    (
        ("Authorization: Bearer\nabcd_password=", "abcd_password"),
        ("Authorization: Basic\nxyz_secret==", "xyz_secret"),
        (r"Authorization: Bearer\nabcd_password=", "abcd_password"),
        (r"Authorization: Basic\nxyz_secret==", "xyz_secret"),
    ),
)
def test_round_15b_cross_line_label_connector_requires_value(
    value: str, credential: str
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  for path, output in _raw_text_path_outputs(te_mod, value).items():
    assert credential not in output, (repr(value), path)


def test_round_14b_rails_token_header_redacts_token_on_all_paths() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  value = 'Authorization: Token token="abc", nonce="x"'
  for path, output in _raw_text_path_outputs(te_mod, value).items():
    assert "abc" not in output, path


def test_round_13_unicode_separator_single_quoted_follower_redacts_status() -> (
    None
):
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  body = "MIIEOWIBAAKCAQEA"
  for separator in ("\u2028", "\u2029"):
    value = (
        "-----BEGIN PRIVATE KEY-----\n"
        f"{body}\n404{separator}File 'app.py', line 42"
    )
    for path, output in _raw_text_path_outputs(te_mod, value).items():
      assert "404" not in output, (repr(separator), path)
      assert body not in output, (repr(separator), path)
      assert "File 'app.py', line 42" in output, (repr(separator), path)


def test_round_13_pem_fragments_accept_form_feed_and_nel_boundaries() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  for separator in ("\f", "\x85"):
    body = f"MIIEOWIB{separator}AAKCAQEA"
    value = f"-----BEGIN PRIVATE KEY-----\n{body}"
    outputs = {
        "text": te_mod.scrub_sensitive_text(value),
        "data": te_mod.scrub_sensitive_data(value),
        "json": json.loads(
            te_mod.scrub_sensitive_text(json.dumps({"msg": value}))
        )["msg"],
    }
    for path, output in outputs.items():
      assert "MIIEOWIB" not in output, (repr(separator), path)
      assert "AAKCAQEA" not in output, (repr(separator), path)


def test_round_13_supplementary_key_connector_split_fails_closed() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "R13KeyConnectorCanary"
  raw = _round_13_large_log_payload(f"password 🔑: {marker}")
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  assert marker not in te_mod.scrub_sensitive_text(raw)
  assert marker not in te_mod.scrub_sensitive_data(raw)
  assert marker not in te_mod.extract_s3_outcome_first(trace)


def test_round_14_escaped_pem_quote_truncation_redacts_status_all_paths() -> (
    None
):
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  begin = "-----BEGIN PRIVATE KEY-----"
  body = "MIIEOWIBAAKCAQEA"
  prefixes = {
      "depth_1_first_break": f"{begin}\\n{body}\n404",
      "depth_1_all_breaks": f"{begin}\\n{body}\\n404",
      "depth_2_first_break": f"{begin}\\\\n{body}\n404",
      "depth_2_all_breaks": f"{begin}\\\\n{body}\\\\n404",
      "malformed_json_depth_1": f'{{"a": "{begin}\\n{body}\\n404',
      "malformed_json_depth_2": f'{{"a": "{begin}\\\\n{body}\\\\n404',
  }
  separators = (r"\n", r"\\n", "\u2028", "\u2029")
  followers = (
      'Error: failed "ok" DEK-Info: AES-128-CBC',
      'Error: failed "ok" Proc-Type: 4,ENCRYPTED',
      'Not Found"unbalanced',
  )
  for case_name, prefix in prefixes.items():
    for separator in separators:
      for follower in followers:
        value = prefix + separator + follower
        outputs = _raw_text_path_outputs(te_mod, value)
        assert len(outputs) == 7
        for path, output in outputs.items():
          assert "404" not in output, (
              case_name,
              repr(separator),
              follower,
              path,
          )
          assert body not in output, (
              case_name,
              repr(separator),
              follower,
              path,
          )

  value = f"{begin}\\n{body}\n404\u2028Not Found"
  raw = json.dumps({"pad": "x" * 140_000, "msg": value}, ensure_ascii=False)
  output = json.loads(te_mod.scrub_sensitive_text(raw))["msg"]
  assert "404" in output
  assert body not in output
  assert output.endswith("Not Found")


def test_round_15_pem_clean_termination_rejects_escaped_markers() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  begin = "-----BEGIN PRIVATE KEY-----"
  body = "MIIEOWIBAAKCAQEA"
  values = (
      begin
      + r"\n"
      + body
      + r"\n404\n"
      + 'Not Found", "x": "line\\nDEK-Info: AES-128-CBC"',
      begin
      + "\n"
      + body
      + "\n404\u2028"
      + 'Not Found", "x": "line\\nDEK-Info: AES-128-CBC"',
      begin
      + r"\\n"
      + body
      + r"\\n404\\n"
      + 'Not Found\\", \\"x\\": \\"line\\\\u000aProc-Type: 4,ENCRYPTED\\"',
  )
  for value in values:
    for path, output in _raw_text_path_outputs(te_mod, value).items():
      assert "404" not in output, (repr(value), path)
      assert body not in output, (repr(value), path)


@pytest.mark.parametrize("marker", ("token", "bearer"))
def test_round_15b_pem_marker_scan_preserves_escaped_backslash_word(
    marker: str,
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  remainder = rf'", "x": "\\{marker}"'
  assert not te_mod._pem_quote_is_clean_json_termination(
      remainder, 0, len(remainder)
  )


def test_round_14_fallback_kv_protected_boundary_fails_closed() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "R14ProtectedKvCanary"
  for message in (
      f"password: hunter🔑Token: {marker}",
      f"Authorization: Basic🔑Token: {marker}",
  ):
    raw = _round_13_large_log_payload(message)
    trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
    outputs = {
        "text": te_mod.scrub_sensitive_text(raw),
        "data": te_mod.scrub_sensitive_data(raw),
        "s3": te_mod.extract_s3_outcome_first(trace),
    }
    for path, output in outputs.items():
      assert marker not in output, (message, path)


@pytest.mark.parametrize(
    ("message", "expected"),
    (
        ("password🔑: R15SplitCanary", "password🔑: [REDACTED]"),
        ("🔑 password: R15PrecedesCanary", "🔑 password: [REDACTED]"),
        (
            "event=🔑 password: R15PrecedesCanary status=ok",
            "event=🔑 password: [REDACTED] status=ok",
        ),
    ),
)
def test_round_15_large_json_supplementary_kv_is_value_scoped(
    message: str, expected: str
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  raw = json.dumps({"pad": "x" * 140_000, "msg": message})
  output = te_mod.scrub_sensitive_text(raw)
  parsed = json.loads(output)
  assert parsed["pad"] == "x" * 140_000
  assert parsed["msg"] == expected


@pytest.mark.parametrize("batch", [False, True])
def test_escaped_supplementary_before_credential_label_is_redacted(
    batch: bool,
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "ReviewCanary42"
  label = "🔑Token: " + marker
  if batch:
    rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2100)]
    rows.append(json.dumps({"msg": label}))
    raw = json.dumps({"log": "\n".join(rows)})
  else:
    raw = json.dumps(
        {"msg": "INFO request completed successfully\n" * 14500 + label}
    )
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  assert (
      marker in te_mod.scrub_sensitive_text(raw),
      marker in te_mod.extract_s3_outcome_first(trace),
  ) == (False, False)


@pytest.mark.parametrize("batch", [False, True])
def test_auth_scheme_cannot_consume_surrogate_label_boundary(
    batch: bool,
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "ExampleMarker35"
  message = "Auth scheme: Bearer\n🔑Token: " + marker
  if batch:
    rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2100)]
    rows += [json.dumps({"msg": message})]
    raw = json.dumps({"log": "\n".join(rows)})
  else:
    raw = json.dumps(
        {"msg": "INFO request completed successfully\n" * 14500 + message}
    )
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  assert marker not in te_mod.scrub_sensitive_text(raw)
  assert marker not in te_mod.extract_s3_outcome_first(trace)


def test_auth_schemes_preserve_surrogate_prefixed_label_for_scrubbing() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "SchemeBoundaryMarker35"
  for scheme in ("Basic", "Token", "ApiKey"):
    for line_break in ("\n", "\r\n"):
      message = f"Auth scheme: {scheme}{line_break}🔑Token: {marker}"
      rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2100)]
      rows.append(json.dumps({"msg": message}))
      raw = json.dumps({"log": "\n".join(rows)})
      trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
      assert marker not in te_mod.scrub_sensitive_text(raw)
      assert marker not in te_mod.extract_s3_outcome_first(trace)


def test_auth_scheme_credential_after_surrogate_fails_closed() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  marker = "SchemeCredentialMarker35"
  for message in (
      f"Bearer 🔑{marker}",
      f"Authorization: Bearer 🔑{marker}",
      f"Basic 🔑{marker}",
  ):
    rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2100)]
    rows.append(json.dumps({"msg": message}))
    raw = json.dumps({"log": "\n".join(rows)})
    trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
    scrubbed = te_mod.scrub_sensitive_text(raw)
    assert marker not in scrubbed
    assert json.loads(scrubbed)["log"].splitlines()[-1] == json.dumps(
        {"msg": "[REDACTED]"}
    )
    assert marker not in te_mod.extract_s3_outcome_first(trace)


def test_surrogate_prefixed_labels_are_redacted() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  labels = (
      "Token: ",
      "Password: ",
      "api_key: ",
      "secret: ",
      "Authorization: Bearer ",
  )
  for label in labels:
    marker = "ReviewCanary" + label.split(":", 1)[0].replace("_", "")
    raw = json.dumps({"msg": "🔑" + label + marker})
    output = json.loads(te_mod.scrub_sensitive_text(raw))["msg"]
    assert marker not in output
    assert output.startswith("🔑" + label.split(":", 1)[0] + ":")

  marker = "ReviewCanaryLargeLabels42"
  value = "INFO request completed successfully\n" * 14500
  value += "\n".join("🔑" + label + marker for label in labels)
  raw = json.dumps({"msg": value})
  trace = {"turns": [{"events": [{"content": {"parts": [{"text": raw}]}}]}]}
  assert marker not in te_mod.scrub_sensitive_text(raw)
  assert marker not in te_mod.extract_s3_outcome_first(trace)


def test_invalid_surrogates_match_main_fallback() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  prefixes = (
      r"\ud83d",
      r"\udd11",
      r"\udd11\ud83d",
      r"\ud83d\u0041",
  )
  # Upstream main preserves these double-escaped invalid sequences. None is
  # interpreted as a single-layer credential boundary.
  for prefix in prefixes:
    value = prefix + " plain suffix"
    raw = json.dumps({"msg": value})
    assert te_mod.scrub_sensitive_text(raw) == raw

  marker = "ReviewCanaryInvalidSurrogate42"
  value = "INFO request completed successfully\n" * 14500
  valid_raw = json.dumps({"msg": value + "🔑Token: " + marker})
  assert marker not in te_mod.scrub_sensitive_text(valid_raw)
  value += "\n".join(prefix + "Token: " + marker for prefix in prefixes)
  assert marker not in te_mod.scrub_sensitive_text(json.dumps({"msg": value}))


def test_surrogate_boundary_mask_avoids_text_collision() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  escaped = r"~/out \ud83d\udd11 done"
  view = te_mod._surrogate_pair_boundary_scan_view(escaped)
  assert view is not None
  scan_text, originals, boundary_char = view
  assert scan_text.startswith("~/out ")
  assert boundary_char != "~"
  assert (
      te_mod._restore_surrogate_pair_scan_view(
          scan_text, originals, boundary_char
      )
      == escaped
  )
  exhausted = "".join(te_mod._SURROGATE_SCAN_BOUNDARY_CHARS)
  assert (
      te_mod._surrogate_pair_boundary_scan_view(exhausted + r"\ud83d\udd11")
      is None
  )

  rows = [json.dumps({"msg": f"job {i}"}) for i in range(2100)]
  rows.append(json.dumps({"msg": "~/out 🔑 done"}))
  raw = json.dumps({"log": "\n".join(rows)})
  # Pinned upstream-main output outside the budget fallback is unchanged.
  assert te_mod.scrub_sensitive_text(raw) == raw


@pytest.mark.parametrize("boundary_index", range(7))
def test_surrogate_boundary_candidates_preserve_label_match(
    boundary_index: int,
) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  candidates = te_mod._SURROGATE_SCAN_BOUNDARY_CHARS
  for label in (
      "Token: ",
      "password: ",
      "api_key: ",
      "secret: ",
      "Authorization: Bearer ",
  ):
    escaped = (
        "".join(candidates[:boundary_index])
        + r"\ud83d\udd11"
        + label
        + "BoundaryCanary42"
    )
    view = te_mod._surrogate_pair_boundary_scan_view(escaped)
    assert view is not None
    scan_text, originals, boundary_char = view
    assert boundary_char == candidates[boundary_index]
    secret_scrubbed = te_mod._apply_escaped_json_secret_rules(scan_text)
    scrubbed = te_mod._scrub_sensitive_kv_in_text(
        secret_scrubbed,
        _depth=1,
        fallback_hops=1,
        allow_nested_decode=False,
        in_escaped_json=True,
    )
    restored = te_mod._restore_surrogate_pair_scan_view(
        scrubbed, originals, boundary_char
    )
    assert restored is not None
    assert "BoundaryCanary42" not in restored


def test_surrogate_mask_consumed_by_password_redaction_is_dropped() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  escaped = r"password: hunter\ud83d\udd112 and ok"
  view = te_mod._surrogate_pair_boundary_scan_view(escaped)
  assert view is not None
  scan_text, originals, boundary_char = view
  scrubbed = te_mod._scrub_sensitive_kv_in_text(
      scan_text,
      _depth=1,
      fallback_hops=1,
      allow_nested_decode=False,
      in_escaped_json=True,
  )
  assert (
      te_mod._restore_surrogate_pair_scan_view(
          scrubbed, originals, boundary_char
      )
      == "password: [REDACTED] and ok"
  )
  assert (
      te_mod._restore_surrogate_pair_scan_view(
          boundary_char * 6, originals, boundary_char
      )
      is None
  )

  rows = [json.dumps({"msg": f"job {i}"}) for i in range(2100)]
  rows.append(json.dumps({"msg": "password: hunter🔑2 and ok"}))
  raw = json.dumps({"log": "\n".join(rows)})
  output = json.loads(te_mod.scrub_sensitive_text(raw))["log"]
  expected_rows = rows[:-1] + [
      json.dumps({"msg": "password: [REDACTED] and ok"})
  ]
  # Pinned upstream-main output: only the password value is redacted.
  assert output == "\n".join(expected_rows)


@pytest.mark.parametrize("codepoint", [0xE0001, 0xF0000])
def test_unsafe_supplementary_pairs_match_main(codepoint: int) -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  escaped = json.dumps(chr(codepoint))[1:-1]
  view = te_mod._surrogate_pair_boundary_scan_view("tag " + escaped + " done")
  assert view == ("tag " + escaped + " done", (), "")

  rows = [json.dumps({"msg": f"✅ job {i}"}) for i in range(2100)]
  rows.append(json.dumps({"msg": "tag " + chr(codepoint) + " done"}))
  raw = json.dumps({"log": "\n".join(rows)})
  expected_rows = rows[:-21] + [
      json.dumps({"msg": "[REDACTED]"}) for _ in range(21)
  ]
  # Pinned upstream-main output: fallback redacts its last 21 rows.
  assert json.loads(te_mod.scrub_sensitive_text(raw))["log"] == "\n".join(
      expected_rows
  )


def test_surrogate_mask_covers_only_adjacent_escape_core() -> None:
  import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

  escaped = r"\\\ud83d\udd11"
  view = te_mod._surrogate_pair_boundary_scan_view(escaped)
  assert view is not None
  scan_text, originals, boundary_char = view
  assert scan_text == r"\\" + boundary_char * 12
  assert originals == (r"\ud83d\udd11",)
  assert (
      te_mod._restore_surrogate_pair_scan_view(
          scan_text, originals, boundary_char
      )
      == escaped
  )
  separated = r"\ud83dX\udd11"
  assert te_mod._surrogate_pair_boundary_scan_view(separated) == (
      separated,
      (),
      "",
  )


class TrajectoryExtractorTest(unittest.TestCase):
  """Tests deterministic S1/S2/S3 trajectory extraction with zero LLM calls."""

  def test_imports_without_bigquery_or_adk(self) -> None:
    with mock.patch.dict(
        sys.modules,
        {
            "google.cloud.bigquery": None,
            "google.adk": None,
            "google.genai": None,
        },
    ):
      if "analytics.trajectory_extractor" in sys.modules:
        del sys.modules["analytics.trajectory_extractor"]
      mod = importlib.import_module("analytics.trajectory_extractor")
      self.assertTrue(hasattr(mod, "extract_s3_outcome_first"))

  def test_s1_gt_s2_gt_s3_and_preserves_trailing_error_under_2048_tokens(
      self,
  ) -> None:
    from analytics.trajectory_extractor import compute_ablation_metrics  # noqa: PLC0415
    from analytics.trajectory_extractor import estimate_tokens
    from analytics.trajectory_extractor import extract_s1_raw_trace
    from analytics.trajectory_extractor import extract_s2_subfields
    from analytics.trajectory_extractor import extract_s3_outcome_first

    trace = _make_bloated_trace(tail_error="CARD_EXPIRED")
    metrics = {
        "root_agent": "customer_ops_agent",
        "has_error": True,
        "tool_call_count": 2,
        "tool_error_count": 1,
        "has_tool_loop": False,
        "turn_latency_ms": 1850,
    }

    with mock.patch.object(
        socket.socket,
        "connect",
        side_effect=AssertionError("Network call forbidden in extractor"),
    ):
      s1 = extract_s1_raw_trace(trace)
      s2 = extract_s2_subfields(trace)
      s3 = extract_s3_outcome_first(trace, metrics=metrics, max_chars=4800)
      ablation = compute_ablation_metrics(trace, metrics=metrics)

    self.assertGreater(len(s1.encode("utf-8")), 25000)
    self.assertGreater(len(s1), len(s2))
    self.assertGreater(len(s2), len(s3))
    self.assertGreater(estimate_tokens(s1), 2048)
    self.assertGreater(estimate_tokens(s2), 2048)
    self.assertLess(estimate_tokens(s3), 1500)
    self.assertLessEqual(len(s3), 4800)

    self.assertTrue(s3.startswith("[OUTCOME:"))
    self.assertIn("root_agent=customer_ops_agent", s3)
    self.assertIn("has_error=True", s3)
    self.assertIn("CARD_EXPIRED", s3)
    self.assertNotIn("<div", s3)
    self.assertNotIn("tok_secret_value_12345", s3)
    self.assertNotIn("SyTestSampleKey", s3)
    self.assertIn("[REDACTED]", s3)

    self.assertTrue(ablation["s1_exceeds_2048"])
    self.assertTrue(ablation["s2_exceeds_2048"])
    self.assertFalse(ablation["s3_exceeds_2048"])
    self.assertEqual(ablation["s3_text"], s3)

  def test_retry_loop_and_strict_max_chars_preserves_outcome_and_tail(
      self,
  ) -> None:
    from analytics.trajectory_extractor import estimate_tokens  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first

    events = [
        {
            "author": "user",
            "content": {
                "role": "user",
                "parts": [{"text": "Look up timeout policy for ORD-7710"}],
            },
        }
    ]
    for idx in range(5):
      events.append(
          {
              "author": "customer_ops_agent",
              "content": {
                  "role": "model",
                  "parts": [
                      {
                          "function_call": {
                              "name": "search_knowledge_base",
                              "args": {
                                  "query": "timeout ORD-7710 " + ("x" * 180)
                              },
                          }
                      }
                  ],
              },
          }
      )
      events.append(
          {
              "author": "customer_ops_agent",
              "content": {
                  "role": "user",
                  "parts": [
                      {
                          "function_response": {
                              "name": "search_knowledge_base",
                              "response": {
                                  "ok": False,
                                  "detail": f"retry_{idx} " + ("padding " * 80),
                                  "error_code": "DEADLINE_EXCEEDED",
                              },
                          }
                      }
                  ],
              },
          }
      )
    events.append(
        {
            "author": "customer_ops_agent",
            "content": {
                "role": "model",
                "parts": [
                    {
                        "text": (
                            "Knowledge base failed with DEADLINE_EXCEEDED after"
                            " retries."
                        )
                    }
                ],
            },
        }
    )
    trace = {
        "agents": {"customer_ops_agent": {"instruction": "x" * 6000}},
        "turns": [{"events": events}],
    }
    s3 = extract_s3_outcome_first(
        trace,
        metrics={
            "root_agent": "customer_ops_agent",
            "has_error": True,
            "tool_call_count": 5,
            "tool_error_count": 5,
            "has_tool_loop": True,
            "turn_latency_ms": 4820,
        },
        max_chars=1200,
    )
    self.assertLessEqual(len(s3), 1200)
    self.assertLess(estimate_tokens(s3), 2048)
    self.assertTrue(s3.startswith("[OUTCOME:"))
    self.assertIn("loop=True", s3)
    self.assertIn("DEADLINE_EXCEEDED", s3)

  def test_empty_trace_and_summarize_ablation(self) -> None:
    from analytics.trajectory_extractor import compute_ablation_metrics  # noqa: PLC0415
    from analytics.trajectory_extractor import estimate_tokens
    from analytics.trajectory_extractor import extract_s2_subfields
    from analytics.trajectory_extractor import extract_s3_outcome_first
    from analytics.trajectory_extractor import summarize_ablation

    self.assertEqual(estimate_tokens(""), 0)
    self.assertEqual(estimate_tokens("abcd"), 1)
    self.assertEqual(estimate_tokens("abcde"), 2)

    self.assertEqual(extract_s2_subfields({}), "")
    s3_empty = extract_s3_outcome_first({})
    self.assertTrue(s3_empty.startswith("[OUTCOME:"))

    row_a = {"ablation": compute_ablation_metrics(_make_bloated_trace())}
    summary = summarize_ablation([row_a])
    self.assertEqual(summary["turn_count"], 1)
    self.assertEqual(summary["ingest_llm_cost_usd"], 0.0)
    self.assertEqual(summary["s1_over_2048_count"], 1)
    self.assertEqual(summary["s3_over_2048_count"], 0)


class ToolsAndClassifierTest(unittest.TestCase):
  """Tests deterministic tools and sanitized_tool_classifier."""

  def test_deterministic_tools_behavior(self) -> None:
    from agent.tools import cancel_order  # noqa: PLC0415
    from agent.tools import check_policy_eligibility
    from agent.tools import export_audit_blob
    from agent.tools import issue_refund
    from agent.tools import lookup_order
    from agent.tools import search_knowledge_base

    healthy_order = lookup_order("ORD-9012")
    self.assertTrue(healthy_order["ok"])
    self.assertEqual(healthy_order["status"], "delivered")

    denied = lookup_order("VIP-0001")
    self.assertFalse(denied["ok"])
    self.assertEqual(denied["error_code"], "PERMISSION_DENIED")

    refund_ok = issue_refund("ORD-9012", "damaged item", 79.0)
    self.assertTrue(refund_ok["ok"])

    refund_err = issue_refund("ORD-8841", "customer request", 120.0)
    self.assertFalse(refund_err["ok"])
    self.assertEqual(refund_err["error_code"], "CARD_EXPIRED")

    kb_timeout = search_knowledge_base("timeout ORD-7710")
    self.assertFalse(kb_timeout["ok"])
    self.assertEqual(kb_timeout["error_code"], "DEADLINE_EXCEEDED")

    kb_ok = search_knowledge_base("warranty return window")
    self.assertTrue(kb_ok["ok"])
    self.assertTrue(kb_ok["articles"])

    policy = check_policy_eligibility("gold", 12)
    self.assertTrue(policy["ok"])
    self.assertTrue(policy["eligible"])

    cancel_err = cancel_order("ORD-6100", "changed mind")
    self.assertFalse(cancel_err["ok"])
    self.assertEqual(cancel_err["error_code"], "SHIPMENT_ALREADY_DISPATCHED")

    blob = export_audit_blob("acct-992", include_html_snapshot=True)
    self.assertTrue(blob["ok"])
    self.assertEqual(blob["warning_code"], "AUDIT_SYNC_WARNING")
    self.assertEqual(blob["tail_code"], "CHECKSUM_MISMATCH")
    self.assertNotIn("error_code", blob)
    self.assertGreater(len(json.dumps(blob)), 10240)
    self.assertIn("<div", blob["html_snapshot"])

  def test_sanitized_tool_classifier_scrubs_secrets_preserves_error_codes(
      self,
  ) -> None:
    from agent.tools import sanitized_tool_classifier  # noqa: PLC0415

    fake_tool = SimpleNamespace(name="issue_refund")
    fake_ctx = SimpleNamespace()
    ok_verdict = sanitized_tool_classifier(
        tool=fake_tool,
        tool_args={"order_id": "ORD-9012"},
        tool_context=fake_ctx,
        result={"ok": True, "refund_id": "REF-3310"},
    )
    self.assertIsNone(ok_verdict)

    oauth = "ya29." + "a0DummyToken12345"
    api_key = "AIza" + "SyDummyKey67890123456"
    verdict = sanitized_tool_classifier(
        tool=fake_tool,
        tool_args={"order_id": "ORD-8841"},
        tool_context=fake_ctx,
        result={
            "ok": False,
            "error_code": "CARD_EXPIRED",
            "message": (
                f"Bearer supersecret99 {oauth} {api_key} "
                "api_key=abc12345 password=hunter2 CARD_EXPIRED"
            ),
        },
    )
    self.assertIsNotNone(verdict)
    self.assertEqual(verdict.status, "ERROR")
    self.assertIn("CARD_EXPIRED", verdict.error_message)
    self.assertNotIn("supersecret99", verdict.error_message)
    self.assertNotIn("a0DummyToken12345", verdict.error_message)
    self.assertNotIn("SyDummyKey67890123456", verdict.error_message)
    self.assertNotIn("abc12345", verdict.error_message)
    self.assertNotIn("hunter2", verdict.error_message)
    self.assertIn("[REDACTED]", verdict.error_message)

  def test_key_aware_redaction_and_basic_auth(self) -> None:
    from agent.tools import sanitized_tool_classifier  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first  # noqa: PLC0415

    trace = {
        "turns": [
            {
                "turn_index": 0,
                "events": [
                    {
                        "author": "customer_ops_agent",
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "function_call": {
                                        "name": "auth_probe",
                                        "args": {
                                            "password": "plain_password_val",
                                            "nested": {
                                                "client_secret": (
                                                    "plain_client_secret"
                                                ),
                                                "auth_token": "plain_auth_tok",
                                                "secret_key": "plain_sec_key",
                                                "apikey": "plain_api_key_val",
                                                "header": (
                                                    "Authorization: Basic"
                                                    " dXNlcjpwYXNz"
                                                ),
                                            },
                                            "total_tokens": 1234,
                                        },
                                    }
                                }
                            ],
                        },
                    }
                ],
            }
        ]
    }
    s3 = extract_s3_outcome_first(trace)
    for leaked in (
        "plain_password_val",
        "plain_client_secret",
        "plain_auth_tok",
        "plain_sec_key",
        "plain_api_key_val",
        "dXNlcjpwYXNz",
    ):
      self.assertNotIn(leaked, s3)
    self.assertIn("total_tokens=1234", s3)

    verdict = sanitized_tool_classifier(
        tool=SimpleNamespace(name="auth_probe"),
        tool_args={},
        tool_context=SimpleNamespace(),
        result={
            "ok": False,
            "error_code": "AUTH_FAILED",
            "message": (
                "Authorization: Basic QWxhZGRpbjpvcGVu apikey=raw_key_99 "
                "auth_token=tok_xyz secret_key=sec_123"
            ),
        },
    )
    self.assertIsNotNone(verdict)
    self.assertIn("AUTH_FAILED", verdict.error_message)
    for leaked in ("QWxhZGRpbjpvcGVu", "raw_key_99", "tok_xyz", "sec_123"):
      self.assertNotIn(leaked, verdict.error_message)

  def test_nested_container_secrets_expanded_keys_and_freetext_redaction(
      self,
  ) -> None:
    from analytics.trajectory_extractor import extract_s3_outcome_first  # noqa: PLC0415
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # Expanded sensitive keys must match without false positives on author/authority.
    for sens in (
        "passphrase",
        "cookie",
        "set_cookie",
        "set-cookie",
        "signing_key",
        "encryption_key",
        "master_key",
        "connection_string",
        "auth",
        "user_auth",
        "auth_data",
        "credentials",
    ):
      self.assertTrue(is_sensitive_key(sens), f"Expected sensitive key: {sens}")
    for benign in ("author", "authority", "authorized_count", "total_tokens"):
      self.assertFalse(
          is_sensitive_key(benign), f"False positive sensitive key: {benign}"
      )

    # Nested dict/list under sensitive keys must be collapsed to [REDACTED].
    nested = scrub_sensitive_data(
        {
            "credentials": {"value": "nested_cred_secret_1"},
            "password": {"nested": "nested_pw_secret_2"},
            "auth": ["nested_auth_tok_3"],
            "passphrase": "plain_passphrase_4",
            "signing_key": "plain_signing_5",
            "encryption_key": "plain_enc_6",
            "master_key": "plain_master_7",
            "connection_string": "postgres://u:p@db/prod",
            "set_cookie": "sid=cookie_secret_8",
            "author": "customer_ops_agent",
            "authority": "payments.example.com",
            "empty_creds": {},
        }
    )
    self.assertEqual(nested["credentials"], "[REDACTED]")
    self.assertEqual(nested["password"], "[REDACTED]")
    self.assertEqual(nested["auth"], "[REDACTED]")
    self.assertEqual(nested["passphrase"], "[REDACTED]")
    self.assertEqual(nested["signing_key"], "[REDACTED]")
    self.assertEqual(nested["encryption_key"], "[REDACTED]")
    self.assertEqual(nested["master_key"], "[REDACTED]")
    self.assertEqual(nested["connection_string"], "[REDACTED]")
    self.assertEqual(nested["set_cookie"], "[REDACTED]")
    self.assertEqual(nested["author"], "customer_ops_agent")
    self.assertEqual(nested["authority"], "payments.example.com")

    # Free-text secret patterns must redact without touching benign phrases.
    scrubbed_text = scrub_sensitive_text(
        "the password is super_pw_11; passphrase is my_pp_22; "
        "api key is my_ak_33; credentials are user:pass_44; "
        "cookie is sess_ck_55; connection string is postgres://u:p@h/db; "
        "error is CARD_EXPIRED; status is delivered"
    )
    for secret in (
        "super_pw_11",
        "my_pp_22",
        "my_ak_33",
        "user:pass_44",
        "sess_ck_55",
        "postgres://u:p@h/db",
    ):
      self.assertNotIn(secret, scrubbed_text)
    self.assertIn("error is CARD_EXPIRED", scrubbed_text)
    self.assertIn("status is delivered", scrubbed_text)

    # End-to-end check inside extract_s3_outcome_first.
    s3 = extract_s3_outcome_first(
        {
            "turns": [
                {
                    "events": [
                        {
                            "author": "customer_ops_agent",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "function_call": {
                                            "name": "vault_call",
                                            "args": {
                                                "credentials": {
                                                    "value": "s3_nested_secret"
                                                },
                                                "author": "customer_ops_agent",
                                            },
                                        }
                                    },
                                    {
                                        "text": (
                                            "Note: the password is"
                                            " s3_freetext_pw and error is"
                                            " CARD_EXPIRED."
                                        )
                                    },
                                ],
                            },
                        }
                    ]
                }
            ]
        }
    )
    self.assertNotIn("s3_nested_secret", s3)
    self.assertNotIn("s3_freetext_pw", s3)
    self.assertIn("CARD_EXPIRED", s3)
    self.assertIn("customer_ops_agent", s3)


class PromptsScenariosAndRunnerTest(unittest.TestCase):
  """Tests scenarios, mock 17-col/22-col schemas, and run_live_demo CLI."""

  def test_system_instruction_and_eight_scenarios(self) -> None:
    from agent.prompts_and_scenarios import build_mock_live_artifacts  # noqa: PLC0415
    from agent.prompts_and_scenarios import DEMO_SCENARIOS
    from agent.prompts_and_scenarios import SYSTEM_INSTRUCTION

    inst_bytes = len(SYSTEM_INSTRUCTION.encode("utf-8"))
    self.assertGreaterEqual(inst_bytes, 4800)
    self.assertLessEqual(inst_bytes, 9000)

    self.assertEqual(len(DEMO_SCENARIOS), 8)
    scenario_ids = [s.scenario_id for s in DEMO_SCENARIOS]
    self.assertEqual(
        scenario_ids,
        [
            "scn_01_healthy_refund",
            "scn_02_exact_card_expired",
            "scn_03_silent_contradiction_refund",
            "scn_04_deadline_retry_loop",
            "scn_05_bloated_audit_blob",
            "scn_06_multi_tool_policy_check",
            "scn_07_permission_denied_lookup",
            "scn_08_silent_contradiction_cancellation",
        ],
    )

    events, eval_turns = build_mock_live_artifacts(
        user_id="demo_user",
        model_name="gemini-4-hydrogen",
    )
    self.assertEqual(len(eval_turns), 8)
    self.assertGreaterEqual(len(events), 32)

    expected_event_cols = {
        "timestamp",
        "event_id",
        "event_type",
        "agent",
        "session_id",
        "invocation_id",
        "user_id",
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
    }
    self.assertEqual(set(events[0].keys()), expected_event_cols)

    for turn in eval_turns:
      # Align strictly with HEAD v_eval_turn (no status or root_agent_name).
      self.assertNotIn("status", turn)
      self.assertNotIn("root_agent_name", turn)
      self.assertIn("has_error", turn)
      self.assertIn("root_agent", turn)
      self.assertIn("has_tool_loop", turn)
      self.assertIn("max_consecutive_identical_tool_calls", turn)
      self.assertIn("distinct_tools_used", turn)
      self.assertIn("error_summary", turn)
      self.assertIn("raw_trace_bytes", turn)
      self.assertIn("trace", turn)
      self.assertIn("agents", turn["trace"])
      self.assertIn("turns", turn["trace"])

    by_id = {t["session_id"]: t for t in eval_turns}
    self.assertTrue(by_id["sess_04_deadline_retry_loop"]["has_tool_loop"])
    self.assertGreaterEqual(
        by_id["sess_04_deadline_retry_loop"][
            "max_consecutive_identical_tool_calls"
        ],
        3,
    )
    self.assertEqual(
        by_id["sess_02_exact_card_expired"]["error_summary"], "CARD_EXPIRED"
    )
    self.assertEqual(
        by_id["sess_08_silent_contradiction_cancellation"]["error_summary"],
        "SHIPMENT_ALREADY_DISPATCHED",
    )
    scn5_turn = by_id["sess_05_bloated_audit_blob"]
    self.assertFalse(scn5_turn["has_error"])
    self.assertEqual(scn5_turn["tool_error_count"], 0)
    self.assertIsNone(scn5_turn["error_summary"])
    self.assertGreater(scn5_turn["ablation"]["s2_tokens_est"], 2048)
    self.assertLess(scn5_turn["ablation"]["s3_tokens_est"], 1000)
    self.assertIn("AUDIT_SYNC_WARNING", scn5_turn["ablation"]["s3_text"])
    self.assertIn("CHECKSUM_MISMATCH", scn5_turn["ablation"]["s3_text"])
    scn5_events = [
        ev
        for ev in events
        if ev["session_id"] == "sess_05_bloated_audit_blob"
        and ev["event_type"] in ("TOOL_COMPLETED", "TOOL_ERROR")
    ]
    self.assertEqual(len(scn5_events), 1)
    self.assertEqual(scn5_events[0]["event_type"], "TOOL_COMPLETED")

  def test_run_live_demo_mock_live_cli_emits_contract_json(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      out_json = Path(tmp) / "live_demo_results.json"
      env = os.environ.copy()
      env["PYTHONDONTWRITEBYTECODE"] = "1"
      env["PYTHONSAFEPATH"] = "1"
      existing_pp = env.get("PYTHONPATH", "")
      env["PYTHONPATH"] = (
          f"{DEMO_DIR}{os.pathsep}{existing_pp}"
          if existing_pp
          else str(DEMO_DIR)
      )
      proc = subprocess.run(
          [
              sys.executable,
              "-m",
              "agent.run_live_demo",
              "--project-id",
              "demo-project",
              "--dataset-id",
              "combined_cuj_trace_search_demo",
              "--table-id",
              "agent_events",
              "--location",
              "US",
              "--agent-location",
              "global",
              "--model",
              "gemini-4-hydrogen",
              "--mock-live",
              "--output-json",
              str(out_json),
          ],
          cwd=str(DEMO_DIR),
          env=env,
          capture_output=True,
          text=True,
          check=False,
      )
      self.assertEqual(
          proc.returncode,
          0,
          f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
      )
      self.assertTrue(out_json.exists())
      payload = json.loads(out_json.read_text(encoding="utf-8"))
      self.assertTrue(payload["mock_live"])
      self.assertEqual(payload["project_id"], "demo-project")
      self.assertEqual(payload["dataset_id"], "combined_cuj_trace_search_demo")
      self.assertEqual(payload["table_id"], "agent_events")
      self.assertEqual(len(payload["session_ids"]), 8)
      self.assertEqual(len(payload["eval_turns"]), 8)
      summary = payload["ablation_summary"]
      self.assertEqual(summary["turn_count"], 8)
      self.assertEqual(summary["ingest_llm_cost_usd"], 0.0)
      self.assertGreater(summary["s1_avg_tokens"], summary["s2_avg_tokens"])
      self.assertGreater(summary["s2_avg_tokens"], summary["s3_avg_tokens"])
      self.assertEqual(summary["s3_over_2048_count"], 0)
      for turn in payload["eval_turns"]:
        abl = turn["ablation"]
        self.assertGreater(abl["s1_bytes"], abl["s2_bytes"])
        self.assertGreater(abl["s2_bytes"], abl["s3_bytes"])
        self.assertLess(abl["s3_tokens_est"], 1500)
        self.assertFalse(abl["s3_exceeds_2048"])
        agent_lines = re.findall(r"(?m)^AGENT:\s*(.+)$", abl["s3_text"])
        self.assertEqual(len(agent_lines), 1)
        if "silent_contradiction" in turn["session_id"]:
          self.assertTrue(turn["has_error"])
          self.assertNotRegex(
              agent_lines[0].lower(),
              r"\b(error|sorry|failed|unable|expired|cannot|declined)\b",
          )
      scn3 = next(
          t
          for t in payload["eval_turns"]
          if t["session_id"] == "sess_03_silent_contradiction_refund"
      )
      self.assertIn("refund has been processed", scn3["ablation"]["s3_text"])
      scn5 = next(
          t
          for t in payload["eval_turns"]
          if t["session_id"] == "sess_05_bloated_audit_blob"
      )
      self.assertFalse(scn5["has_error"])
      self.assertEqual(scn5["tool_error_count"], 0)
      self.assertIsNone(scn5["error_summary"])
      self.assertGreater(scn5["ablation"]["s2_tokens_est"], 2048)
      self.assertLess(scn5["ablation"]["s3_tokens_est"], 1000)
      self.assertIn("AUDIT_SYNC_WARNING", scn5["ablation"]["s3_text"])
      self.assertIn("CHECKSUM_MISMATCH", scn5["ablation"]["s3_text"])

  def test_live_plugin_lifecycle_uses_flush_and_shutdown(self) -> None:
    from agent import run_live_demo  # noqa: PLC0415

    fake_plugin = mock.MagicMock()
    fake_plugin.flush = mock.AsyncMock()
    fake_plugin.shutdown = mock.AsyncMock()

    async def _run_test() -> None:
      await run_live_demo._shutdown_bqaa_plugin(fake_plugin)

    asyncio.run(_run_test())
    fake_plugin.flush.assert_awaited_once()
    fake_plugin.shutdown.assert_awaited_once_with(
        close_background_transport=True
    )

  def test_run_demo_succeeds_inside_running_event_loop_and_async_entry(
      self,
  ) -> None:
    from agent import run_live_demo  # noqa: PLC0415
    from agent.prompts_and_scenarios import build_mock_live_artifacts  # noqa: PLC0415

    _, sample_turns = build_mock_live_artifacts(
        user_id="demo_user", model_name="gemini-4-hydrogen"
    )
    sample_turn = sample_turns[:1]
    seen_threads: list[int] = []

    async def _fake_live(
        **kwargs: object,
    ) -> tuple[list[str], list[dict], list[dict]]:
      del kwargs
      seen_threads.append(threading.get_ident())
      await asyncio.sleep(0)
      return (
          [sample_turn[0]["session_id"]],
          sample_turn,
          [
              {
                  "scenario_id": "scn_01_healthy_refund",
                  "session_id": sample_turn[0]["session_id"],
                  "tools_called": ["lookup_order"],
                  "response": "Refund completed.",
              }
          ],
      )

    caller_thread = threading.get_ident()
    with mock.patch.object(
        run_live_demo, "_run_live_scenarios", side_effect=_fake_live
    ):

      async def _inside_jupyter_loop() -> tuple[dict, dict]:
        sync_payload = run_live_demo.run_demo(
            project_id="demo-project",
            dataset_id="combined_cuj_trace_search_demo",
            mock_live=False,
        )
        async_payload = await run_live_demo.run_demo_async(
            project_id="demo-project",
            dataset_id="combined_cuj_trace_search_demo",
            mock_live=False,
        )
        return sync_payload, async_payload

      sync_res, async_res = asyncio.run(_inside_jupyter_loop())

      self.assertFalse(sync_res["mock_live"])
      self.assertEqual(len(sync_res["session_ids"]), 1)
      self.assertFalse(async_res["mock_live"])
      self.assertEqual(len(async_res["session_ids"]), 1)
      # Sync run_demo inside an active event loop delegates to a worker thread;
      # run_demo_async awaits directly on the caller event loop thread.
      self.assertEqual(len(seen_threads), 2)
      self.assertNotEqual(seen_threads[0], caller_thread)
      self.assertEqual(seen_threads[1], caller_thread)

      # Also verify normal CLI path (no active running event loop).
      cli_res = run_live_demo.run_demo(
          project_id="demo-project",
          dataset_id="combined_cuj_trace_search_demo",
          mock_live=False,
      )
      self.assertEqual(seen_threads[2], caller_thread)
      self.assertEqual(cli_res["ablation_summary"]["turn_count"], 1)

  def test_live_demo_disables_create_views_enforces_ownership_and_scrubs_errors(
      self,
  ) -> None:
    from agent import run_live_demo  # noqa: PLC0415
    import google.cloud.bigquery as bq_mod  # noqa: PLC0415

    # 1. BigQueryLoggerConfig in _run_live_scenarios must set create_views=False.
    captured_configs: list[dict] = []

    class _FakeLoggerConfig:

      def __init__(self, **kwargs):
        captured_configs.append(kwargs)

    class _FakePlugin:

      def __init__(self, **kwargs):
        del kwargs

      async def flush(self):
        return None

      async def shutdown(self, **kwargs):
        del kwargs
        return None

    fake_bq_client = mock.MagicMock()
    fake_bq_client.get_table.return_value = SimpleNamespace(
        labels={"bqaa_demo": "combined_cuj_trace_search"}
    )
    fake_adk_pkg = types.ModuleType("google.adk")
    fake_adk_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugins_pkg = types.ModuleType("google.adk.plugins")
    fake_plugins_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugin_mod = SimpleNamespace(
        BigQueryAgentAnalyticsPlugin=_FakePlugin,
        BigQueryLoggerConfig=_FakeLoggerConfig,
    )
    fake_adk_modules = {
        "google.adk": fake_adk_pkg,
        "google.adk.plugins": fake_plugins_pkg,
        "google.adk.plugins.bigquery_agent_analytics_plugin": fake_plugin_mod,
    }

    async def _fake_single(**kwargs):
      return {
          "scenario_id": kwargs["scenario"].scenario_id,
          "session_id": kwargs["session_id"],
          "tools_called": [],
          "response": "ok",
      }

    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=fake_bq_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", side_effect=_fake_single
        ),
        mock.patch.object(
            run_live_demo,
            "_materialize_and_fetch_live_eval_turns",
            return_value=[],
        ),
    ):
      asyncio.run(
          run_live_demo._run_live_scenarios(
              project_id="demo-project",
              dataset_id="demo_ds",
              table_id="agent_events",
              eval_turns_table="eval_turns",
              location="US",
              agent_location="global",
              model_name="gemini-4-hydrogen",
              user_id="demo_user",
              timeout_sec=10,
          )
      )
    self.assertEqual(len(captured_configs), 1)
    self.assertFalse(captured_configs[0]["create_views"])

    # 2. _materialize_and_fetch_live_eval_turns must STILL enforce ownership
    #    under ImportError of analytics.index_and_search (never skip guard!).
    unowned_client = mock.MagicMock()
    unowned_client.get_table.return_value = SimpleNamespace(labels=None)
    with (
        mock.patch.dict(sys.modules, {"analytics.index_and_search": None}),
        mock.patch.object(bq_mod, "Client", return_value=unowned_client),
    ):
      with self.assertRaisesRegex(RuntimeError, "missing demo ownership label"):
        run_live_demo._materialize_and_fetch_live_eval_turns(
            project_id="demo-project",
            dataset_id="demo_ds",
            table_id="agent_events",
            eval_turns_table="eval_turns",
            location="US",
            session_ids=["s1"],
        )
    unowned_client.query.assert_not_called()

    # 3. Non-404 get_table errors must re-raise rather than look absent.
    forbidden_client = mock.MagicMock()
    forbidden_client.get_table.side_effect = PermissionError("403 forbidden")
    with (
        mock.patch.dict(sys.modules, {"analytics.index_and_search": None}),
        mock.patch.object(bq_mod, "Client", return_value=forbidden_client),
    ):
      with self.assertRaises(PermissionError):
        run_live_demo._materialize_and_fetch_live_eval_turns(
            project_id="demo-project",
            dataset_id="demo_ds",
            table_id="agent_events",
            eval_turns_table="eval_turns",
            location="US",
            session_ids=["s1"],
        )
    forbidden_client.query.assert_not_called()

    # 4. Confirmed 404 NotFound passes guard and scrubs error_summary on fetch.
    class _NotFound(Exception):
      code = 404

    ok_client = mock.MagicMock()
    ok_client.get_table.side_effect = _NotFound("table not found")

    def _fake_fetch_query(sql_text, job_config=None):
      del job_config
      job = mock.MagicMock()
      if "SELECT * FROM" in sql_text:
        job.result.return_value = [
            {
                "session_id": "s1",
                "invocation_id": "inv_1",
                "root_agent": "customer_ops_agent",
                "has_error": True,
                "error_summary": "the password is leaked_live_pw CARD_EXPIRED",
                "trace": {},
            }
        ]
      else:
        job.result.return_value = []
      return job

    ok_client.query.side_effect = _fake_fetch_query
    with (
        mock.patch.dict(sys.modules, {"analytics.index_and_search": None}),
        mock.patch.object(bq_mod, "Client", return_value=ok_client),
    ):
      rows = run_live_demo._materialize_and_fetch_live_eval_turns(
          project_id="demo-project",
          dataset_id="demo_ds",
          table_id="agent_events",
          eval_turns_table="eval_turns",
          location="US",
          session_ids=["s1"],
      )
    self.assertEqual(len(rows), 1)
    self.assertNotIn("leaked_live_pw", rows[0]["error_summary"])
    self.assertIn("CARD_EXPIRED", rows[0]["error_summary"])
    # Confirmed 404 must emit CREATE TABLE without OR REPLACE (closes TOCTOU).
    ddl_sql = ok_client.query.call_args_list[0].args[0]
    self.assertIn("CREATE TABLE", ddl_sql)
    self.assertNotIn("CREATE OR REPLACE TABLE", ddl_sql)

  def test_expanded_redaction_embedded_json_and_diagnostic_preservation(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Expanded sensitive key spellings (camelCase, plurals, DSN/JWT/OAuth).
    payload = {
        "secrets": {"a": "sec_plural_val"},
        "secretAccessKey": "camel_sak_val",
        "github_token": "gh_tok_val",
        "jwt": "jwt_raw_val",
        "oauth": "oauth_raw_val",
        "dsn": "postgres://u:dsn_pw@host/db",
        "database_url": "mysql://u:dburl_pw@host/db",
        "aws_secret_access_key": "aws_sak_val",
        "csrf_token": "csrf_raw_val",
        "pwd": "pwd_raw_val",
        # Safe diagnostic metadata keys must NOT be over-redacted.
        "auth_error": "PERMISSION_DENIED",
        "auth_status": "forbidden",
        "credential_type": "oauth_service_account",
        "author": "alice",
    }
    scrubbed = scrub_sensitive_data(payload)
    for leak in (
        "sec_plural_val",
        "camel_sak_val",
        "gh_tok_val",
        "jwt_raw_val",
        "oauth_raw_val",
        "dsn_pw",
        "dburl_pw",
        "aws_sak_val",
        "csrf_raw_val",
        "pwd_raw_val",
    ):
      self.assertNotIn(leak, json.dumps(scrubbed))
    self.assertEqual(scrubbed["auth_error"], "PERMISSION_DENIED")
    self.assertEqual(scrubbed["auth_status"], "forbidden")
    self.assertEqual(scrubbed["credential_type"], "oauth_service_account")
    self.assertEqual(scrubbed["author"], "alice")

    # 2. Unified free-text forms + embedded JSON containers inside strings.
    raw_text = (
        "the api_key is free_api_1; client_secret is free_cs_2; "
        "the password is: free_pw_3; pwd is free_pwd_4; "
        "passwords are free_pws_5; aws_secret_access_key=free_aws_6; "
        "csrf_token=free_csrf_7; "
        'payload={"password": {"nested": "emb_json_pw"}, '
        '"credentials": ["emb_json_c1", "emb_json_c2"], '
        '"auth_error": "CARD_EXPIRED"}'
    )
    cleaned = scrub_sensitive_text(raw_text)
    for leak in (
        "free_api_1",
        "free_cs_2",
        "free_pw_3",
        "free_pwd_4",
        "free_pws_5",
        "free_aws_6",
        "free_csrf_7",
        "emb_json_pw",
        "emb_json_c1",
        "emb_json_c2",
    ):
      self.assertNotIn(leak, cleaned)
    self.assertIn("CARD_EXPIRED", cleaned)

    # 3. N1: Env-style / prefixed free-text keys must be redacted without
    #    over-matching benign identifiers.
    env_text = (
        "DB_PASSWORD=hunter2 db_password: db_pw_2 {'db_password': 'dict_pw_3'} "
        "x_api_key=x_key_4 stripe_api_key=sk_live_5 "
        "GOOGLE_CLIENT_SECRET=cs_99 REDIS_AUTH_TOKEN=rt_88 "
        "ANTHROPIC_API_KEY=ak_77 passwordless=true DB_PASSWORD_FILE=/etc/pw "
        "total_tokens=42 prompt_token=18 status is delivered CARD_EXPIRED"
    )
    cleaned_env = scrub_sensitive_text(env_text)
    for leak in (
        "hunter2",
        "db_pw_2",
        "dict_pw_3",
        "x_key_4",
        "sk_live_5",
        "cs_99",
        "rt_88",
        "ak_77",
    ):
      self.assertNotIn(leak, cleaned_env)
    for keep in (
        "passwordless=true",
        "DB_PASSWORD_FILE=/etc/pw",
        "total_tokens=42",
        "prompt_token=18",
        "status is delivered",
        "CARD_EXPIRED",
    ):
      self.assertIn(keep, cleaned_env)

    # 4. N2: Sensitive *_code / *_auth / auth_response_uri keys redacted while
    #    benign diagnostic keys stay preserved.
    n2_payload = {
        "authorization_code": "auth_code_val_1",
        "secret_code": "sec_code_val_2",
        "auth_code": "ac_val_3",
        "auth_response_uri": "https://app.example/cb?code=uri_secret_4",
        "basic_auth": "basic_secret_5",
        "proxy_auth": "proxy_secret_6",
        "http_auth": "http_secret_7",
        "auth_error": "PERMISSION_DENIED",
        "auth_status": "forbidden",
        "credential_type": "oauth_service_account",
        "author": "alice",
        "authority": "idp.example.com",
    }
    n2_scrubbed = scrub_sensitive_data(n2_payload)
    for leak in (
        "auth_code_val_1",
        "sec_code_val_2",
        "ac_val_3",
        "uri_secret_4",
        "basic_secret_5",
        "proxy_secret_6",
        "http_secret_7",
    ):
      self.assertNotIn(leak, json.dumps(n2_scrubbed))
    self.assertEqual(n2_scrubbed["auth_error"], "PERMISSION_DENIED")
    self.assertEqual(n2_scrubbed["auth_status"], "forbidden")
    self.assertEqual(n2_scrubbed["credential_type"], "oauth_service_account")
    self.assertEqual(n2_scrubbed["author"], "alice")
    self.assertEqual(n2_scrubbed["authority"], "idp.example.com")

    # 5. N3: Deep/pathological unclosed bracket runs complete quickly without
    #    RecursionError and still redact trailing JSON secrets.
    bracket_bomb = ("[" * 20_000) + ' {"password": {"nested": "tail_pw_ok"}}'
    scrubbed_bomb = scrub_sensitive_text(bracket_bomb)
    self.assertNotIn("tail_pw_ok", scrubbed_bomb)
    deep_obj = ('{"a": ' * 500) + ' {"credentials": ["deep_tail_secret"]}'
    scrubbed_deep = scrub_sensitive_text(deep_obj)
    self.assertNotIn("deep_tail_secret", scrubbed_deep)

    # 6. N1b: Base-parity camelCase / concatenated free-text secret forms +
    #    non-overmatch keep-list.
    base_parity_cases = (
        ("PGPASSWORD=pg1", ("pg1",)),
        ("newPassword=np1", ("np1",)),
        ("?oldPassword=a1&newPassword=b1", ("a1", "b1")),
        ("{userPassword: 'up1'}", ("up1",)),
        ("googleApiKey=gk1", ("gk1",)),
        ("stripeApiKey=sk1", ("sk1",)),
        ("myClientSecret=mc1", ("mc1",)),
        ("fbAccessToken=fb1", ("fb1",)),
        ("dbpassword: dp1", ("dp1",)),
    )
    for sample, secrets_to_hide in base_parity_cases:
      with self.subTest(sample=sample):
        out = scrub_sensitive_text(sample)
        for secret in secrets_to_hide:
          self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", out)

    keep_cases = (
        "passwordless=true",
        "DB_PASSWORD_FILE=/etc/pw",
        "total_tokens=42",
        "prompt_token=18",
        "status is delivered",
        "secretary is Bob",
        "cookies=3",
        "credential_type=oauth",
        "NOPASSWD_FILE=/etc/sudoers",
        "CARD_EXPIRED",
    )
    for keep_sample in keep_cases:
      with self.subTest(keep_sample=keep_sample):
        self.assertEqual(scrub_sensitive_text(keep_sample), keep_sample)

  def test_run_live_scenarios_upfront_guard_503_fail_closed_and_none_labels(
      self,
  ) -> None:
    from agent import run_live_demo  # noqa: PLC0415
    import google.cloud.bigquery as bq_mod  # noqa: PLC0415

    class _FakeLoggerConfig:

      def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.clustering_fields = ["event_type", "agent", "user_id"]

    class _FakePlugin:

      def __init__(self, **kwargs):
        del kwargs

      async def flush(self):
        return None

      async def shutdown(self, **kwargs):
        del kwargs
        return None

    fake_adk_pkg = types.ModuleType("google.adk")
    fake_adk_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugins_pkg = types.ModuleType("google.adk.plugins")
    fake_plugins_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugin_mod = SimpleNamespace(
        BigQueryAgentAnalyticsPlugin=_FakePlugin,
        BigQueryLoggerConfig=_FakeLoggerConfig,
        _get_events_schema=lambda: [
            bq_mod.SchemaField("timestamp", "TIMESTAMP"),
            bq_mod.SchemaField("event_type", "STRING"),
        ],
    )
    fake_adk_modules = {
        "google.adk": fake_adk_pkg,
        "google.adk.plugins": fake_plugins_pkg,
        "google.adk.plugins.bigquery_agent_analytics_plugin": fake_plugin_mod,
    }

    # 1. Unowned eval_turns_table fails upfront BEFORE loading ADK or running LLMs.
    unowned_eval_client = mock.MagicMock()
    unowned_eval_client.get_table.return_value = SimpleNamespace(
        labels={"owner": "other_team"}
    )
    single_mock = mock.AsyncMock()
    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=unowned_eval_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", single_mock
        ),
    ):
      with self.assertRaisesRegex(RuntimeError, "missing demo ownership label"):
        asyncio.run(
            run_live_demo._run_live_scenarios(
                project_id="demo-project",
                dataset_id="demo_ds",
                table_id="agent_events",
                eval_turns_table="eval_turns",
                location="US",
                agent_location="global",
                model_name="gemini-4-hydrogen",
                user_id="demo_user",
                timeout_sec=10,
            )
        )
    single_mock.assert_not_awaited()

    # 2. events_fqn probe returning 503 fails closed without calling update_table.
    class _NotFound(Exception):
      code = 404

    class _ServiceUnavailable(Exception):
      code = 503

    err503_client = mock.MagicMock()

    def _get_table_503(fqn: str):
      if fqn.endswith(".eval_turns"):
        raise _NotFound("absent")
      raise _ServiceUnavailable("backend 503")

    err503_client.get_table.side_effect = _get_table_503
    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=err503_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", single_mock
        ),
    ):
      with self.assertRaises(_ServiceUnavailable):
        asyncio.run(
            run_live_demo._run_live_scenarios(
                project_id="demo-project",
                dataset_id="demo_ds",
                table_id="agent_events",
                eval_turns_table="eval_turns",
                location="US",
                agent_location="global",
                model_name="gemini-4-hydrogen",
                user_id="demo_user",
                timeout_sec=10,
            )
        )
    err503_client.update_table.assert_not_called()
    single_mock.assert_not_awaited()

    # 3. Confirmed 404 on events_fqn creates table atomically with label
    #    BEFORE running scenarios, and never calls update_table post-run.
    new_tbl_client = mock.MagicMock()
    new_tbl_client.get_table.side_effect = _NotFound("absent")

    async def _fake_single(**kwargs):
      return {
          "scenario_id": kwargs["scenario"].scenario_id,
          "session_id": kwargs["session_id"],
          "tools_called": [],
          "response": "ok",
      }

    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=new_tbl_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", side_effect=_fake_single
        ),
        mock.patch.object(
            run_live_demo,
            "_materialize_and_fetch_live_eval_turns",
            return_value=[],
        ),
    ):
      asyncio.run(
          run_live_demo._run_live_scenarios(
              project_id="demo-project",
              dataset_id="demo_ds",
              table_id="agent_events",
              eval_turns_table="eval_turns",
              location="US",
              agent_location="global",
              model_name="gemini-4-hydrogen",
              user_id="demo_user",
              timeout_sec=10,
          )
      )
    new_tbl_client.update_table.assert_not_called()
    new_tbl_client.create_table.assert_called_once()
    created_arg = new_tbl_client.create_table.call_args.args[0]
    self.assertTrue(created_arg.schema)
    self.assertTrue(any(f.name == "timestamp" for f in created_arg.schema))
    self.assertIsNotNone(created_arg.time_partitioning)
    self.assertEqual(
        created_arg.time_partitioning.type_, bq_mod.TimePartitioningType.DAY
    )
    self.assertEqual(created_arg.time_partitioning.field, "timestamp")
    self.assertEqual(
        created_arg.clustering_fields, ["event_type", "agent", "user_id"]
    )
    self.assertEqual(
        created_arg.labels, {"bqaa_demo": "combined_cuj_trace_search"}
    )
    self.assertFalse(new_tbl_client.create_table.call_args.kwargs["exists_ok"])

    # 4. Public get_events_schema is preferred over private _get_events_schema.
    pub_tbl_client = mock.MagicMock()
    pub_tbl_client.get_table.side_effect = _NotFound("absent")
    public_plugin_mod = SimpleNamespace(
        BigQueryAgentAnalyticsPlugin=_FakePlugin,
        BigQueryLoggerConfig=_FakeLoggerConfig,
        get_events_schema=lambda: [
            bq_mod.SchemaField("timestamp", "TIMESTAMP"),
            bq_mod.SchemaField("public_marker", "STRING"),
        ],
        _get_events_schema=lambda: [
            bq_mod.SchemaField("timestamp", "TIMESTAMP"),
            bq_mod.SchemaField("private_marker", "STRING"),
        ],
    )
    with (
        mock.patch.dict(
            sys.modules,
            {
                **fake_adk_modules,
                "google.adk.plugins.bigquery_agent_analytics_plugin": (
                    public_plugin_mod
                ),
            },
        ),
        mock.patch.object(bq_mod, "Client", return_value=pub_tbl_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", side_effect=_fake_single
        ),
        mock.patch.object(
            run_live_demo,
            "_materialize_and_fetch_live_eval_turns",
            return_value=[],
        ),
    ):
      asyncio.run(
          run_live_demo._run_live_scenarios(
              project_id="demo-project",
              dataset_id="demo_ds",
              table_id="agent_events",
              eval_turns_table="eval_turns",
              location="US",
              agent_location="global",
              model_name="gemini-4-hydrogen",
              user_id="demo_user",
              timeout_sec=10,
          )
      )
    pub_created = pub_tbl_client.create_table.call_args.args[0]
    self.assertIn("public_marker", [f.name for f in pub_created.schema])

    # 5. Missing schema resolver, empty schema, or schema lacking timestamp
    #    must fail closed with RuntimeError without calling create_table.
    for bad_mod_name, bad_plugin_mod in (
        (
            "missing_resolver",
            SimpleNamespace(
                BigQueryAgentAnalyticsPlugin=_FakePlugin,
                BigQueryLoggerConfig=_FakeLoggerConfig,
            ),
        ),
        (
            "empty_schema",
            SimpleNamespace(
                BigQueryAgentAnalyticsPlugin=_FakePlugin,
                BigQueryLoggerConfig=_FakeLoggerConfig,
                _get_events_schema=lambda: [],
            ),
        ),
        (
            "missing_timestamp",
            SimpleNamespace(
                BigQueryAgentAnalyticsPlugin=_FakePlugin,
                BigQueryLoggerConfig=_FakeLoggerConfig,
                _get_events_schema=lambda: [
                    bq_mod.SchemaField("event_type", "STRING")
                ],
            ),
        ),
    ):
      with self.subTest(bad_schema_case=bad_mod_name):
        fail_client = mock.MagicMock()
        fail_client.get_table.side_effect = _NotFound("absent")
        with (
            mock.patch.dict(
                sys.modules,
                {
                    **fake_adk_modules,
                    "google.adk.plugins.bigquery_agent_analytics_plugin": (
                        bad_plugin_mod
                    ),
                },
            ),
            mock.patch.object(bq_mod, "Client", return_value=fail_client),
            mock.patch.object(
                run_live_demo, "_run_single_live_scenario", single_mock
            ),
        ):
          with self.assertRaisesRegex(
              RuntimeError,
              "Unable to resolve BigQueryAgentAnalyticsPlugin events schema"
              " with timestamp field",
          ):
            asyncio.run(
                run_live_demo._run_live_scenarios(
                    project_id="demo-project",
                    dataset_id="demo_ds",
                    table_id="agent_events",
                    eval_turns_table="eval_turns",
                    location="US",
                    agent_location="global",
                    model_name="gemini-4-hydrogen",
                    user_id="demo_user",
                    timeout_sec=10,
                )
            )
        fail_client.create_table.assert_not_called()

  def test_events_table_ownership_conflict_and_http_503_notfound(self) -> None:
    from agent import run_live_demo  # noqa: PLC0415
    from analytics.table_guard import _is_bq_not_found_error  # noqa: PLC0415
    import google.cloud.bigquery as bq_mod  # noqa: PLC0415

    class _NotFound(Exception):
      code = 404

    class _Conflict(Exception):
      code = 409

    # Class named NotFound carrying HTTP 503 must NOT be treated as 404.
    class NotFound(Exception):
      code = 503

    self.assertFalse(_is_bq_not_found_error(NotFound("transient 503")))

    plugin_inits: list[dict] = []

    class _FakeLoggerConfig:

      def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.clustering_fields = ["event_type", "agent", "user_id"]

    class _FakePlugin:

      def __init__(self, **kwargs):
        plugin_inits.append(kwargs)

      async def flush(self):
        return None

      async def shutdown(self, **kwargs):
        del kwargs
        return None

    fake_adk_pkg = types.ModuleType("google.adk")
    fake_adk_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugins_pkg = types.ModuleType("google.adk.plugins")
    fake_plugins_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_plugin_mod = SimpleNamespace(
        BigQueryAgentAnalyticsPlugin=_FakePlugin,
        BigQueryLoggerConfig=_FakeLoggerConfig,
        _get_events_schema=lambda: [
            bq_mod.SchemaField("timestamp", "TIMESTAMP"),
            bq_mod.SchemaField("event_type", "STRING"),
        ],
    )
    fake_adk_modules = {
        "google.adk": fake_adk_pkg,
        "google.adk.plugins": fake_plugins_pkg,
        "google.adk.plugins.bigquery_agent_analytics_plugin": fake_plugin_mod,
    }
    single_mock = mock.AsyncMock()

    # 1. Pre-existing unowned agent_events rejected BEFORE logger starts.
    unowned_events_client = mock.MagicMock()

    def _get_unowned_events(fqn: str):
      if fqn.endswith(".eval_turns"):
        raise _NotFound("absent")
      return SimpleNamespace(labels={"owner": "other_team"})

    unowned_events_client.get_table.side_effect = _get_unowned_events
    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=unowned_events_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", single_mock
        ),
    ):
      with self.assertRaisesRegex(RuntimeError, "missing demo ownership label"):
        asyncio.run(
            run_live_demo._run_live_scenarios(
                project_id="demo-project",
                dataset_id="demo_ds",
                table_id="agent_events",
                eval_turns_table="eval_turns",
                location="US",
                agent_location="global",
                model_name="gemini-4-hydrogen",
                user_id="demo_user",
                timeout_sec=10,
            )
        )
    self.assertEqual(plugin_inits, [])
    unowned_events_client.create_table.assert_not_called()
    unowned_events_client.update_table.assert_not_called()
    single_mock.assert_not_awaited()

    # 2. NotFound(code=503) re-raises instead of creating or starting logger.
    err503_client = mock.MagicMock()

    def _get_503(fqn: str):
      if fqn.endswith(".eval_turns"):
        raise _NotFound("absent")
      raise NotFound("backend unavailable")

    err503_client.get_table.side_effect = _get_503
    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=err503_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", single_mock
        ),
    ):
      with self.assertRaises(NotFound):
        asyncio.run(
            run_live_demo._run_live_scenarios(
                project_id="demo-project",
                dataset_id="demo_ds",
                table_id="agent_events",
                eval_turns_table="eval_turns",
                location="US",
                agent_location="global",
                model_name="gemini-4-hydrogen",
                user_id="demo_user",
                timeout_sec=10,
            )
        )
    self.assertEqual(plugin_inits, [])
    err503_client.create_table.assert_not_called()

    # 3. 409 Conflict during create_table against unowned table fails closed.
    conflict_unowned_client = mock.MagicMock()
    ev_calls = {"n": 0}

    def _get_conflict_unowned(fqn: str):
      if fqn.endswith(".eval_turns"):
        raise _NotFound("absent")
      ev_calls["n"] += 1
      if ev_calls["n"] == 1:
        raise _NotFound("absent initially")
      return SimpleNamespace(labels={"owner": "concurrent_other"})

    conflict_unowned_client.get_table.side_effect = _get_conflict_unowned
    conflict_unowned_client.create_table.side_effect = _Conflict(
        "already exists"
    )
    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(
            bq_mod, "Client", return_value=conflict_unowned_client
        ),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", single_mock
        ),
    ):
      with self.assertRaisesRegex(RuntimeError, "missing demo ownership label"):
        asyncio.run(
            run_live_demo._run_live_scenarios(
                project_id="demo-project",
                dataset_id="demo_ds",
                table_id="agent_events",
                eval_turns_table="eval_turns",
                location="US",
                agent_location="global",
                model_name="gemini-4-hydrogen",
                user_id="demo_user",
                timeout_sec=10,
            )
        )
    self.assertEqual(plugin_inits, [])
    single_mock.assert_not_awaited()

    # 4. 409 Conflict during create_table against demo-owned table succeeds.
    conflict_owned_client = mock.MagicMock()
    ev_calls_ok = {"n": 0}

    def _get_conflict_owned(fqn: str):
      if fqn.endswith(".eval_turns"):
        raise _NotFound("absent")
      ev_calls_ok["n"] += 1
      if ev_calls_ok["n"] == 1:
        raise _NotFound("absent initially")
      return SimpleNamespace(labels={"bqaa_demo": "combined_cuj_trace_search"})

    conflict_owned_client.get_table.side_effect = _get_conflict_owned
    conflict_owned_client.create_table.side_effect = _Conflict("already exists")

    async def _fake_single(**kwargs):
      return {
          "scenario_id": kwargs["scenario"].scenario_id,
          "session_id": kwargs["session_id"],
          "tools_called": [],
          "response": "ok",
      }

    with (
        mock.patch.dict(sys.modules, fake_adk_modules),
        mock.patch.object(bq_mod, "Client", return_value=conflict_owned_client),
        mock.patch.object(
            run_live_demo, "_run_single_live_scenario", side_effect=_fake_single
        ),
        mock.patch.object(
            run_live_demo,
            "_materialize_and_fetch_live_eval_turns",
            return_value=[],
        ),
    ):
      asyncio.run(
          run_live_demo._run_live_scenarios(
              project_id="demo-project",
              dataset_id="demo_ds",
              table_id="agent_events",
              eval_turns_table="eval_turns",
              location="US",
              agent_location="global",
              model_name="gemini-4-hydrogen",
              user_id="demo_user",
              timeout_sec=10,
          )
      )
    self.assertEqual(len(plugin_inits), 1)
    conflict_owned_client.update_table.assert_not_called()

  def test_quoted_container_freetext_budget_tail_and_parent_bypass_redaction(
      self,
  ) -> None:
    from agent.tools import sanitized_tool_classifier  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first  # noqa: PLC0415
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Free-text sensitive key + balanced/quoted/unterminated values.
    err_cred = scrub_sensitive_text(
        'CARD_EXPIRED credentials={"value":"x_sec"}'
    )
    self.assertIn("CARD_EXPIRED", err_cred)
    self.assertNotIn("x_sec", err_cred)
    self.assertNotIn('"value"', err_cred)
    self.assertEqual(err_cred, "CARD_EXPIRED credentials=[REDACTED]")

    py_auth = scrub_sensitive_text(
        "CARD_EXPIRED auth={'token': 'py_tok_1', 'nested': {'k': 'py_val_2'}}"
        " tail=ok"
    )
    self.assertNotIn("py_tok_1", py_auth)
    self.assertNotIn("py_val_2", py_auth)
    self.assertIn("CARD_EXPIRED", py_auth)
    self.assertIn("tail=ok", py_auth)

    list_sec = scrub_sensitive_text(
        'secrets=[{"a": "list_s1"}, "list_s2"] status=done'
    )
    self.assertNotIn("list_s1", list_sec)
    self.assertNotIn("list_s2", list_sec)
    self.assertIn("status=done", list_sec)

    for quoted_case, secret_piece, keep_piece in (
        ('password="my secret with spaces" ok=1', "with spaces", "ok=1"),
        ("password: 'my secret with spaces', ok=2", "with spaces", "ok=2"),
        (
            'the password is "secret with spaces" and status is delivered',
            "with spaces",
            "status is delivered",
        ),
        (
            r'password="escaped \"quote\" secret" ok=3',
            "secret",
            "ok=3",
        ),
        ('password="unterminated secret tail', "secret tail", "password="),
        (
            'credentials={"unterminated": "container_tail',
            "container_tail",
            "credentials=",
        ),
    ):
      out = scrub_sensitive_text(quoted_case)
      self.assertNotIn(secret_piece, out)
      self.assertIn(keep_piece, out)
      self.assertIn("[REDACTED]", out)

    # 2. Budget exhaustion in _scrub_embedded_json_segments never leaks tail.
    many_objs = ("{} " * 40) + '{"password": {"nested": "tail_leak_40"}}'
    scrubbed_many = scrub_sensitive_text(many_objs)
    self.assertNotIn("tail_leak_40", scrubbed_many)
    self.assertIn("[REDACTED]", scrubbed_many)

    large_brackets = ("[" * 20_000) + ' {"password": {"nested": "tail_leak"}}'
    scrubbed_large = scrub_sensitive_text(large_brackets)
    self.assertNotIn("tail_leak", scrubbed_large)
    self.assertIn("[REDACTED]", scrubbed_large)

    oversized_json = (
        '{"padding": "'
        + ("a" * 17_000)
        + '", "password": {"nested": "oversized_leak"}}'
    )
    scrubbed_oversized = scrub_sensitive_text(oversized_json)
    self.assertNotIn("oversized_leak", scrubbed_oversized)

    # 3. Structured parent keys (auth_result, credentials_result, authentication,
    #    and container-valued auth_error) must redact while scalar diagnostics stay.
    for key_name in ("auth_result", "credentials_result", "authentication"):
      self.assertTrue(is_sensitive_key(key_name))
    self.assertFalse(is_sensitive_key("auth_error", is_container=False))
    self.assertTrue(is_sensitive_key("auth_error", is_container=True))

    structured = scrub_sensitive_data(
        {
            "auth_result": {"value": "s1_leak"},
            "credentials_result": {"value": "s2_leak"},
            "authentication": {"value": "s3_leak"},
            "auth_error": {"secret": "s4_leak"},
            "auth_status": "forbidden",
            "credential_type": "oauth_service_account",
            "oauth_state": "state_nonce_ok",
            "author": "customer_ops_agent",
            "authority": "payments.example.com",
        }
    )
    self.assertEqual(structured["auth_result"], "[REDACTED]")
    self.assertEqual(structured["credentials_result"], "[REDACTED]")
    self.assertEqual(structured["authentication"], "[REDACTED]")
    self.assertEqual(structured["auth_error"], "[REDACTED]")
    self.assertEqual(structured["auth_status"], "forbidden")
    self.assertEqual(structured["credential_type"], "oauth_service_account")
    self.assertEqual(structured["oauth_state"], "state_nonce_ok")
    self.assertEqual(structured["author"], "customer_ops_agent")
    self.assertEqual(structured["authority"], "payments.example.com")

    # Also verify end-to-end inside classifier and extract_s3_outcome_first.
    verdict = sanitized_tool_classifier(
        tool=SimpleNamespace(name="auth_probe"),
        tool_args={},
        tool_context=SimpleNamespace(),
        result={
            "ok": False,
            "error_code": "CARD_EXPIRED",
            "message": 'CARD_EXPIRED credentials={"value":"clf_leak"}',
        },
    )
    self.assertIsNotNone(verdict)
    self.assertIn("CARD_EXPIRED", verdict.error_message)
    self.assertNotIn("clf_leak", verdict.error_message)

    s3 = extract_s3_outcome_first(
        {
            "turns": [
                {
                    "events": [
                        {
                            "author": "customer_ops_agent",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "function_call": {
                                            "name": "auth_check",
                                            "args": {
                                                "auth_result": {
                                                    "value": "s3_ar_leak"
                                                },
                                                "credentials_result": {
                                                    "value": "s3_cr_leak"
                                                },
                                                "authentication": {
                                                    "value": "s3_an_leak"
                                                },
                                            },
                                        }
                                    },
                                    {
                                        "text": (
                                            "CARD_EXPIRED"
                                            ' credentials={"value":"s3_str_leak"}'
                                        )
                                    },
                                ],
                            },
                        }
                    ]
                }
            ]
        },
        metrics={
            "has_error": True,
            "error_summary": 'CARD_EXPIRED credentials={"value":"s3_sum_leak"}',
        },
    )
    for leaked in (
        "s3_ar_leak",
        "s3_cr_leak",
        "s3_an_leak",
        "s3_str_leak",
        "s3_sum_leak",
    ):
      self.assertNotIn(leaked, s3)
    self.assertIn("CARD_EXPIRED", s3)

  def test_multiline_unterminated_quotes_unified_kv_parity_and_bomb_perf(
      self,
  ) -> None:
    from analytics.index_and_search import _scrub_error_summary  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first  # noqa: PLC0415
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. P1-1: Unterminated / oversized quoted values fail closed to EOS.
    p1_1_cases = (
        ('password="line1\nSECRET_LINE_2', "SECRET_LINE_2"),
        (
            'credentials=\'{\n  "value": "my_secret",\n  "pad": "truncated',
            "my_secret",
        ),
        (
            'private_key="-----BEGIN PRIVATE'
            " KEY-----\nMIIEvQIBADANBgkqhkiG9w0_SECRET",
            "MIIEvQIBADANBgkqhkiG9w0_SECRET",
        ),
        (
            'credentials="hdr\n' + ("B" * 16500) + 'TAIL_SECRET"',
            "TAIL_SECRET",
        ),
    )
    for sample, secret_val in p1_1_cases:
      with self.subTest(p1_1=secret_val):
        scrubbed = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)

    # 2. P1-2: Unified dynamic KV scrubbing across scrub_sensitive_text,
    #    error_summary, and S3 trajectory.
    p1_2_cases = (
        ('CARD_EXPIRED auth_error={"value":"LEAK_AE_VAL"}', "LEAK_AE_VAL"),
        (
            "CARD_EXPIRED auth_error={'value':'LEAK_AE_SQ_VAL'}",
            "LEAK_AE_SQ_VAL",
        ),
        (
            'CARD_EXPIRED authentication_result={"value":"LEAK_AUTH_RES"}',
            "LEAK_AUTH_RES",
        ),
        (
            'CARD_EXPIRED credentials_payload={"value":"LEAK_CRED_PAY"}',
            "LEAK_CRED_PAY",
        ),
        (
            'CARD_EXPIRED credential_data={"value":"LEAK_CRED_DATA"}',
            "LEAK_CRED_DATA",
        ),
        ('credentials=\n{"value":"LEAK_ML_EQ"}', "LEAK_ML_EQ"),
        ("myPwd=secret_mypwd", "secret_mypwd"),
    )
    for sample, secret_val in p1_2_cases:
      with self.subTest(p1_2=secret_val):
        out_txt = scrub_sensitive_text(sample)
        out_err = _scrub_error_summary(sample)
        out_s3 = extract_s3_outcome_first(
            {
                "turns": [
                    {
                        "events": [
                            {
                                "author": "support_agent",
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": sample}],
                                },
                            }
                        ]
                    }
                ]
            },
            metrics={"has_error": True, "error_summary": sample},
        )
        for surface_name, rendered in (
            ("text", out_txt),
            ("error_summary", out_err),
            ("s3", out_s3),
        ):
          self.assertNotIn(secret_val, rendered, msg=surface_name)
          self.assertIn("[REDACTED]", rendered, msg=surface_name)
        if "CARD_EXPIRED" in sample:
          self.assertIn("CARD_EXPIRED", out_txt)
          self.assertIn("CARD_EXPIRED", out_err)
          self.assertIn("CARD_EXPIRED", out_s3)

    # 3. P2-2: Dict/text parity for all secret keys + all benign keep forms.
    secret_parity_pairs = (
        ("DB_PASSWORD", "sec_db_pw"),
        ("PGPASSWORD", "sec_pg_pw"),
        ("myPwd", "sec_my_pwd"),
        ("auth_result", "sec_auth_res"),
        ("credentials_result", "sec_cred_res"),
        ("authentication", "sec_authn"),
        ("db_password", "sec_db_pw2"),
        ("x_api_key", "sec_x_api"),
        ("stripe_api_key", "sec_stripe_api"),
        ("GOOGLE_CLIENT_SECRET", "sec_gcs"),
        ("REDIS_AUTH_TOKEN", "sec_redis_tok"),
        ("ANTHROPIC_API_KEY", "sec_anth_api"),
        ("newPassword", "sec_new_pw"),
        ("oldPassword", "sec_old_pw"),
        ("userPassword", "sec_user_pw"),
        ("googleApiKey", "sec_g_api"),
        ("stripeApiKey", "sec_s_api"),
        ("myClientSecret", "sec_mcs"),
        ("fbAccessToken", "sec_fb_tok"),
        ("dbpassword", "sec_dbpw3"),
    )
    for key_name, val in secret_parity_pairs:
      with self.subTest(secret_parity=key_name):
        self.assertTrue(is_sensitive_key(key_name, is_container=False))
        d_out = scrub_sensitive_data({key_name: val})
        self.assertEqual(d_out[key_name], "[REDACTED]")
        t_out = scrub_sensitive_text(f"{key_name}={val}")
        self.assertNotIn(val, t_out)
        self.assertIn("[REDACTED]", t_out)

    # Container auth_error redacts in both dict and text.
    self.assertTrue(is_sensitive_key("auth_error", is_container=True))
    self.assertEqual(
        scrub_sensitive_data({"auth_error": {"value": "cnt_ae"}})["auth_error"],
        "[REDACTED]",
    )

    benign_kv_parity = (
        ("passwordless", "true", "passwordless=true"),
        (
            "DB_PASSWORD_FILE",
            "/var/run/secrets/db_pw",
            "DB_PASSWORD_FILE=/var/run/secrets/db_pw",
        ),
        ("NOPASSWD_FILE", "/etc/sudoers", "NOPASSWD_FILE=/etc/sudoers"),
        ("total_tokens", "1542", "total_tokens=1542"),
        ("prompt_token", "412", "prompt_token=412"),
        ("auth_error", "PERMISSION_DENIED", "auth_error: PERMISSION_DENIED"),
        ("auth_status", "forbidden", "auth_status: forbidden"),
        (
            "credential_type",
            "oauth_service_account",
            "credential_type: oauth_service_account",
        ),
        ("author", "alice", "author: alice"),
        ("authority", "ca", "authority: ca"),
    )
    for key_name, val, text_form in benign_kv_parity:
      with self.subTest(benign_parity=key_name):
        self.assertFalse(is_sensitive_key(key_name, is_container=False))
        d_out = scrub_sensitive_data({key_name: val})
        self.assertEqual(d_out[key_name], val)
        self.assertEqual(scrub_sensitive_text(text_form), text_form)
    # Numeric cookies counts are preserved while cookie jars/strings redact.
    self.assertTrue(is_sensitive_key("cookies", is_container=False))
    self.assertEqual(scrub_sensitive_data({"cookies": 3})["cookies"], 3)
    self.assertEqual(scrub_sensitive_data({"cookies": "3"})["cookies"], "3")
    self.assertEqual(scrub_sensitive_text("cookies=3"), "cookies=3")
    self.assertEqual(
        scrub_sensitive_data({"cookies": {"sessionid": "s_val"}})["cookies"],
        "[REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": "sessionid=s_val"})["cookies"],
        "[REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_data({"request": {"cookies": ["sessionid=s_val"]}})[
            "request"
        ]["cookies"],
        "[REDACTED]",
    )
    for cookie_text in (
        'cookies={"sessionid": "s_val"}',
        'cookies="sessionid=s_val"',
        'request.cookies=["sessionid=s_val"]',
    ):
      out_c = scrub_sensitive_text(cookie_text)
      self.assertNotIn("s_val", out_c)
      self.assertIn("[REDACTED]", out_c)
    self.assertEqual(scrub_sensitive_text("CARD_EXPIRED"), "CARD_EXPIRED")
    self.assertEqual(
        scrub_sensitive_text("status is delivered"), "status is delivered"
    )

    # 4. Pathological bracket bombs remain sub-second with zero leaks.
    for bomb_name, bomb_text, tail_secret in (
        ("open_200k", ("[" * 200_000) + " password=bomb_s1", "bomb_s1"),
        ("mismatch_50k", ("[}" * 50_000) + " password=bomb_s2", "bomb_s2"),
    ):
      with self.subTest(bomb=bomb_name):
        scrubbed_bomb, elapsed = _timed_scrub_median_sec(
            scrub_sensitive_text, bomb_text
        )
        self.assertLess(elapsed, 5.0, f"{bomb_name} took {elapsed:.3f}s")
        self.assertNotIn(tail_secret, scrubbed_bomb)
        self.assertIn("[REDACTED]", scrubbed_bomb)

  def test_preceding_word_perf_and_repr_escaped_dotted_numbered_keys(
      self,
  ) -> None:
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. O(N^2) regression guard: repeated multiword tail keys on one line.
    long_line = ("x code=1 " * 25_000) + "password=tail7"
    scrubbed_long, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, long_line
    )
    self.assertLess(elapsed, 5.0, f"long_line took {elapsed:.3f}s")
    self.assertNotIn("tail7", scrubbed_long)
    self.assertTrue(scrubbed_long.endswith("password=[REDACTED]"))

    # 2. Python bytes/string reprs, tuples, constructors, escaped quotes,
    #    dotted keys, and numbered/plural sensitive keys.
    secret_cases = (
        ("bytes_sq", "password=b'my_bytes_secret'", "my_bytes_secret"),
        ("bytes_dq", 'password=b"my_bytes_secret"', "my_bytes_secret"),
        ("raw_bytes", "password=rb'raw_bytes_sec'", "raw_bytes_sec"),
        (
            "tuple_pw",
            "password=('user_x', 'secret_pass_tuple')",
            "secret_pass_tuple",
        ),
        (
            "tuple_auth_err",
            "auth_error=('secret_ae_tuple',)",
            "secret_ae_tuple",
        ),
        (
            "ctor_creds",
            "credentials=Credentials(value='ctor_secret')",
            "ctor_secret",
        ),
        (
            "ctor_secret_str",
            "password=SecretStr('my_secret')",
            "my_secret",
        ),
        (
            "escaped_dq_spaces",
            r"password=\"my secret with spaces\" ok=1",
            "my secret with spaces",
        ),
        (
            "escaped_dq_inner",
            r"password=\"a \\\"inner\\\" b\" ok=1",
            "inner",
        ),
        (
            "escaped_dq_unterminated",
            'password=\\"unterminated\nsecret_tail',
            "secret_tail",
        ),
        (
            "dotted_sq",
            "{'db.password': 'dot_secret'}",
            "dot_secret",
        ),
        (
            "dotted_dq",
            '{"db.password": "dot_secret"}',
            "dot_secret",
        ),
        ("numbered_pw", "password1=s1", "s1"),
        ("numbered_apikey", "apiKey2=s2", "s2"),
        ("plural_apikeys", 'api_keys=["k1"]', "k1"),
    )
    for label, sample, secret_val in secret_cases:
      with self.subTest(secret_case=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if "ok=1" in sample:
          self.assertIn("ok=1", out)

    # Dict/text parity for dotted, numbered, and plural sensitive keys.
    self.assertEqual(
        scrub_sensitive_data({"db.password": "dot_secret"})["db.password"],
        "[REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_data({"password1": "s1"})["password1"], "[REDACTED]"
    )
    self.assertEqual(
        scrub_sensitive_data({"apiKey2": "s2"})["apiKey2"], "[REDACTED]"
    )
    self.assertEqual(
        scrub_sensitive_data({"api_keys": ["k1"]})["api_keys"], "[REDACTED]"
    )
    self.assertTrue(is_sensitive_key("db.password"))
    self.assertTrue(is_sensitive_key("password1"))
    self.assertTrue(is_sensitive_key("apiKey2"))
    self.assertTrue(is_sensitive_key("api_keys"))

    # 3. Benign keys and phrases remain preserved.
    benign_cases = (
        (
            "DB_PASSWORD_FILE",
            "/var/run/db_pw",
            "DB_PASSWORD_FILE=/var/run/db_pw",
        ),
        ("NOPASSWD_FILE", "/etc/sudoers", "NOPASSWD_FILE=/etc/sudoers"),
        ("passwordless", "true", "passwordless=true"),
        ("auth_error", "CARD_EXPIRED", 'auth_error="CARD_EXPIRED"'),
        ("auth_error", "invalid_grant", "auth_error=invalid_grant"),
        ("auth_status", "forbidden", "auth_status=forbidden"),
        (
            "credential_type",
            "oauth_service_account",
            "credential_type=oauth_service_account",
        ),
        ("total_tokens", "1542", "total_tokens=1542"),
        ("prompt_token", "412", "prompt_token=412"),
        ("author", "alice", "author=alice"),
        ("authority", "payments.example.com", "authority=payments.example.com"),
    )
    for key_name, val, text_form in benign_cases:
      with self.subTest(benign_case=f"{key_name}:{val}"):
        self.assertFalse(is_sensitive_key(key_name, is_container=False))
        self.assertEqual(scrub_sensitive_data({key_name: val})[key_name], val)
        self.assertEqual(scrub_sensitive_text(text_form), text_form)
    # Numeric cookies remain preserved while structured cookie values redact.
    self.assertEqual(scrub_sensitive_data({"cookies": 3})["cookies"], 3)
    self.assertEqual(scrub_sensitive_text("cookies=3"), "cookies=3")
    self.assertEqual(
        scrub_sensitive_data({"cookies": {"sessionid": "s_val"}})["cookies"],
        "[REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_text("status is delivered"), "status is delivered"
    )

  def test_cookie_jars_nextline_merge_base_diagnostics_large_json_and_503_guard(
      self,
  ) -> None:
    from unittest.mock import MagicMock  # noqa: PLC0415

    from analytics.table_guard import _is_bq_conflict_error  # noqa: PLC0415
    from analytics.table_guard import _is_bq_not_found_error  # noqa: PLC0415
    from analytics.table_guard import assert_demo_table_ownership_or_absent  # noqa: PLC0415
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Cookie jars & cookie strings redact while numeric counts survive.
    self.assertEqual(
        scrub_sensitive_data({"cookies": {"sessionid": "abc"}}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": ["sessionid=abc"]}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"request": {"cookies": ["sessionid=abc"]}}),
        {"request": {"cookies": "[REDACTED]"}},
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": "sessionid=abc"}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"set_cookies": 3}),
        {"set_cookies": "[REDACTED]"},
    )
    self.assertEqual(scrub_sensitive_data({"cookies": 3}), {"cookies": 3})
    self.assertEqual(scrub_sensitive_data({"cookies": "3"}), {"cookies": "3"})
    self.assertEqual(
        scrub_sensitive_data({"credential_count": 3}),
        {"credential_count": 3},
    )
    self.assertEqual(
        scrub_sensitive_data({"credential_count": "3"}),
        {"credential_count": "3"},
    )
    self.assertEqual(
        scrub_sensitive_data({"credential_count": {"secret": "x"}}),
        {"credential_count": "[REDACTED]"},
    )
    self.assertEqual(scrub_sensitive_text("cookies=3"), "cookies=3")
    self.assertEqual(scrub_sensitive_text("cookies: 3"), "cookies: 3")
    self.assertEqual(
        scrub_sensitive_text("credential_count=3"), "credential_count=3"
    )
    for sample, secret_val in (
        ('cookies={"sessionid":"s_val"}', "s_val"),
        ('cookies=["sid=s_val"]', "s_val"),
        ('cookies="sessionid=s_val"', "s_val"),
        ("cookies=sessionid=s_val", "s_val"),
        ('request.cookies=["sid=s_val"]', "s_val"),
        ('credential_count={"value": "cc_sec"}', "cc_sec"),
    ):
      with self.subTest(cookie_or_count=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 2. Next-line bare values after sensitive keys redact cleanly.
    for sample, secret_val in (
        ("CARD_EXPIRED password:\n  nextline_sec", "nextline_sec"),
        ("password is:\nnextline_sec2", "nextline_sec2"),
        ("credentials:\n  nextline_sec3", "nextline_sec3"),
        ('credentials=\n{"value":"nl_json_sec"}', "nl_json_sec"),
    ):
      with self.subTest(nextline=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if "CARD_EXPIRED" in sample:
          self.assertIn("CARD_EXPIRED", out)

    # 3. Merge-base key spellings redact while benign neighbors stay intact.
    for key_name, val in (
        ("passWord", "pw_sec"),
        ("mysecret", "ms_sec"),
        ("usercredentials", "uc_sec"),
        ("mypwd", "mp_sec"),
    ):
      with self.subTest(merge_base_key=key_name):
        self.assertTrue(is_sensitive_key(key_name, is_container=False))
        self.assertEqual(
            scrub_sensitive_data({key_name: val})[key_name], "[REDACTED]"
        )
        out = scrub_sensitive_text(f"{key_name}={val}")
        self.assertNotIn(val, out)
        self.assertIn("[REDACTED]", out)
    self.assertEqual(
        scrub_sensitive_text("secretary=alice author=bob authority=ca"),
        "secretary=alice author=bob authority=ca",
    )

    # 4. Preserved scalar diagnostics vs redacted containers/tokens.
    self.assertEqual(
        scrub_sensitive_data({"authentication_result": "FAILED"}),
        {"authentication_result": "FAILED"},
    )
    self.assertEqual(
        scrub_sensitive_text("authentication_result=failed"),
        "authentication_result=failed",
    )
    self.assertEqual(
        scrub_sensitive_data({"authentication_result": {"value": "ar_sec"}}),
        {"authentication_result": "[REDACTED]"},
    )
    self.assertNotIn(
        "ar_sec",
        scrub_sensitive_text('authentication_result={"value": "ar_sec"}'),
    )
    self.assertEqual(
        scrub_sensitive_data({"authentication": "failed"}),
        {"authentication": "failed"},
    )
    self.assertEqual(
        scrub_sensitive_text("Authentication: failed"),
        "Authentication: failed",
    )
    self.assertEqual(
        scrub_sensitive_text("Authentication:\n  failed"),
        "Authentication:\n  failed",
    )
    self.assertEqual(
        scrub_sensitive_data({"authentication": {"value": "auth_cnt_sec"}}),
        {"authentication": "[REDACTED]"},
    )
    for sample, secret_val in (
        ("Authentication: raw_secret_tok", "raw_secret_tok"),
        ('authentication={"token": "auth_tok_sec"}', "auth_tok_sec"),
    ):
      out = scrub_sensitive_text(sample)
      self.assertNotIn(secret_val, out)
      self.assertIn("[REDACTED]", out)

    # 5. Large ordinary JSON (>17 KiB) and 50 [] citations keep CARD_EXPIRED
    #    while tail / nested / Unicode-escaped secrets still redact.
    large_items = ",".join(f'{{"id":{i},"ok":true}}' for i in range(1100))
    large_ordinary = f'{{"items":[{large_items}]}} ERROR: CARD_EXPIRED'
    self.assertGreater(len(large_ordinary), 17_000)
    out_large_ord = scrub_sensitive_text(large_ordinary)
    self.assertIn("ERROR: CARD_EXPIRED", out_large_ord)
    self.assertNotIn("[REDACTED]", out_large_ord)

    cite_nums = ("[1] " * 50) + "ERROR: CARD_EXPIRED"
    self.assertEqual(scrub_sensitive_text(cite_nums), cite_nums)
    cite_info = ("[INFO] " * 50) + "ERROR: CARD_EXPIRED"
    self.assertEqual(scrub_sensitive_text(cite_info), cite_info)

    for label, sample, secret_val in (
        (
            "after_40_empty_objs",
            ("{} " * 40) + '{"password": "tail_sec_40"} ERROR: CARD_EXPIRED',
            "tail_sec_40",
        ),
        (
            "after_40_nonempty_objs",
            ('{"k":1} ' * 40)
            + '{"password": {"nested": "tail_sec_nonempty"}}'
            + " ERROR: CARD_EXPIRED",
            "tail_sec_nonempty",
        ),
        (
            "after_50_citations",
            ("[1] " * 50) + '{"password": "cite_sec"} ERROR: CARD_EXPIRED',
            "cite_sec",
        ),
        (
            "after_20k_brackets",
            ("[" * 20_000)
            + ' {"password": {"nested": "b20k_sec"}} ERROR: CARD_EXPIRED',
            "b20k_sec",
        ),
        (
            "inside_large_json",
            '{"padding": "'
            + ("a" * 17_000)
            + '", "password": {"nested": "big_sec"}} ERROR: CARD_EXPIRED',
            "big_sec",
        ),
        (
            "unicode_key_in_large_json",
            '{"padding": "'
            + ("a" * 17_000)
            + '", "\\u0070assword": "uni_sec"} ERROR: CARD_EXPIRED',
            "uni_sec",
        ),
        (
            "unicode_key_after_40_objs",
            ('{"k":1} ' * 40)
            + '{"\\u0070assword": "uni_sec_40"} ERROR: CARD_EXPIRED',
            "uni_sec_40",
        ),
    ):
      with self.subTest(budget_case=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("CARD_EXPIRED", out)

    # 6. NotFound/Conflict with HTTP 503 on response.status_code fail closed.
    class NotFoundWith404(Exception):
      code = 404

      def __init__(self, msg: str, *, response: object = None) -> None:
        super().__init__(msg)
        self.response = response

    class NotFoundNoCode(Exception):

      def __init__(self, msg: str, *, response: object = None) -> None:
        super().__init__(msg)
        self.response = response

    class ConflictWith409(Exception):
      code = 409

      def __init__(self, msg: str, *, response: object = None) -> None:
        super().__init__(msg)
        self.response = response

    exc_nf_404_503 = NotFoundWith404(
        "upstream 503", response=SimpleNamespace(status_code=503)
    )
    exc_nf_nocode_503 = NotFoundNoCode(
        "upstream 503", response=SimpleNamespace(status_code=503)
    )
    exc_cf_409_503 = ConflictWith409(
        "upstream 503", response=SimpleNamespace(status_code=503)
    )
    self.assertFalse(_is_bq_not_found_error(exc_nf_404_503))
    self.assertFalse(_is_bq_not_found_error(exc_nf_nocode_503))
    self.assertFalse(_is_bq_conflict_error(exc_cf_409_503))

    for exc_503 in (exc_nf_404_503, exc_nf_nocode_503):
      mock_bq = MagicMock()
      mock_bq.get_table.side_effect = exc_503
      with self.assertRaises(type(exc_503)):
        assert_demo_table_ownership_or_absent(
            mock_bq, "demo-proj", "agent_ops", "agent_events"
        )

  def test_post_budget_escaped_slash_long_keys_nextline_and_cookie_ids(
      self,
  ) -> None:
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    long_pw_key = ("very_long_prefix_" * 4) + "password"
    self.assertGreaterEqual(len(long_pw_key), 65)
    nested_esc = (
        r'"{\"password\": \"esc_sec\", '
        r'\"\\u0070assword\": \"esc_uni_sec\"}"'
    )
    tail_blob = (
        f'{{"nested": {nested_esc}, "db/password": "slash_sec", '
        f'"{long_pw_key}": "long_sec"}} ERROR: CARD_EXPIRED'
    )
    post_32_payload = ('{"k":1} ' * 35) + tail_blob
    large_20k_payload = (
        '{"padding": "'
        + ("a" * 20_500)
        + f'", "nested": {nested_esc}, "db/password": "slash_sec", '
        + f'"{long_pw_key}": "long_sec"}} ERROR: CARD_EXPIRED'
    )
    self.assertGreater(len(large_20k_payload), 20_480)

    for label, sample in (
        ("post_32_objects", post_32_payload),
        ("over_20kib_json", large_20k_payload),
    ):
      with self.subTest(case=label):
        out = scrub_sensitive_text(sample)
        for secret_val in ("esc_sec", "esc_uni_sec", "slash_sec", "long_sec"):
          self.assertNotIn(secret_val, out)
        self.assertIn("CARD_EXPIRED", out)

    # Dict and single-quoted parity for slash-separated sensitive keys.
    self.assertTrue(is_sensitive_key("db/password"))
    self.assertEqual(
        scrub_sensitive_data({"db/password": "slash_sec"})["db/password"],
        "[REDACTED]",
    )
    sq_slash = scrub_sensitive_text("{'db/password': 'sq_slash_sec'}")
    self.assertNotIn("sq_slash_sec", sq_slash)
    self.assertIn("[REDACTED]", sq_slash)

    # Next-line consecutive sensitive KV vs bare value vs blank-line boundary.
    self.assertEqual(
        scrub_sensitive_text("password:\ntoken: sec_colon_nextline"),
        "password:\ntoken: [REDACTED]",
    )
    db_url_out = scrub_sensitive_text("database_url:\n  postgres://u:p@host")
    self.assertNotIn("postgres://u:p@host", db_url_out)
    self.assertEqual(db_url_out, "database_url:\n  [REDACTED]")
    user_pw_out = scrub_sensitive_text("password:\n  user:pass123")
    self.assertNotIn("pass123", user_pw_out)
    self.assertEqual(user_pw_out, "password:\n  [REDACTED]")
    self.assertEqual(
        scrub_sensitive_text("password:\n\nERROR: CARD_EXPIRED"),
        "password:\n\nERROR: CARD_EXPIRED",
    )

    # Long / leading-zero numeric cookie IDs and non-finite floats redact
    # while short numeric counts stay preserved.
    cookie_id_out = scrub_sensitive_text('cookies="00481923819283"')
    self.assertNotIn("00481923819283", cookie_id_out)
    self.assertIn("[REDACTED]", cookie_id_out)
    long_cookie_out = scrub_sensitive_text('cookies="9876543210"')
    self.assertNotIn("9876543210", long_cookie_out)
    self.assertIn("[REDACTED]", long_cookie_out)
    self.assertEqual(
        scrub_sensitive_data({"cookies": "00481923819283"}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": "9876543210"}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": float("nan")}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"cookies": float("inf")}),
        {"cookies": "[REDACTED]"},
    )
    self.assertEqual(scrub_sensitive_text("cookies=3"), "cookies=3")
    self.assertEqual(scrub_sensitive_data({"cookies": 3}), {"cookies": 3})
    self.assertEqual(scrub_sensitive_data({"cookies": "3"}), {"cookies": "3"})
    self.assertEqual(scrub_sensitive_data({"cookies": "0"}), {"cookies": "0"})
    self.assertEqual(
        scrub_sensitive_data({"cookies": "120"}), {"cookies": "120"}
    )

  def test_json_keys_arrays_tight_counts_auth_result_s3_bytes_and_cookies(
      self,
  ) -> None:
    from analytics.trajectory_extractor import _flatten_structured_value  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Full RFC 8259 JSON keys, string arrays, and double-encoded backslash
    #    escapes across budget/size tails.
    pad_17k = "a" * 17_000
    long_300_key = ("a" * 300) + "_password"
    tail_cases = (
        (
            "colon_key_over_16k",
            f'{{"body": "{pad_17k}", "request:password": "v_colon"}}'
            " ERROR: CARD_EXPIRED",
            ("v_colon",),
        ),
        (
            "after_33_objs",
            ('{"k":1} ' * 33)
            + '{"request:password": "v_after32"} '
            + '{"auth_result": {"value": "v_ar32"}} ERROR: CARD_EXPIRED',
            ("v_after32", "v_ar32"),
        ),
        (
            "escaped_slash_over_16k",
            f'{{"body": "{pad_17k}", "db\\/password": "v_escslash"}}'
            " ERROR: CARD_EXPIRED",
            ("v_escslash",),
        ),
        (
            "long_300_key_over_16k",
            f'{{"body": "{pad_17k}", "{long_300_key}": "v_long300"}}'
            " ERROR: CARD_EXPIRED",
            ("v_long300",),
        ),
        (
            "dollar_and_digit_keys_over_16k",
            f'{{"body": "{pad_17k}", "$secret": "v_dollar",'
            ' "0_password": "v_zero"} ERROR: CARD_EXPIRED',
            ("v_dollar", "v_zero"),
        ),
        (
            "string_array_tab",
            '["password:\\t v_arrtab"] ERROR: CARD_EXPIRED',
            ("v_arrtab",),
        ),
        (
            "string_array_tab_over_16k",
            f'["{pad_17k}", "password:\\t v_arrtab_big"] ERROR: CARD_EXPIRED',
            ("v_arrtab_big",),
        ),
        (
            "string_array_literal_tab_over_16k",
            f'["{pad_17k}", "password:\t v_arr_littab"] ERROR: CARD_EXPIRED',
            ("v_arr_littab",),
        ),
        (
            "double_encoded_trailing_backslash",
            r"\"password\": \"v_bs5\\\\\" ERROR: CARD_EXPIRED",
            ("v_bs5",),
        ),
    )
    for label, sample, secrets in tail_cases:
      with self.subTest(tail_case=label):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("CARD_EXPIRED", out)

    # 2. Tight small-count allowlist (0..999) and authentication_result status.
    for text_case, sec in (
        ("password_count=234567", "234567"),
        ("password_count=12", "12"),
        ("credential_count=123456", "123456"),
        ("cookies=456789", "456789"),
        ("cookies=1000", "1000"),
        ("cookies=003", "003"),
        ("authentication_result=opaque_tok_9f8a7b6c", "opaque_tok_9f8a7b6c"),
    ):
      with self.subTest(redacted_text=text_case):
        out = scrub_sensitive_text(text_case)
        self.assertNotIn(sec, out)
        self.assertIn("[REDACTED]", out)

    for key_name, bad_val in (
        ("password_count", 234567),
        ("password_count", 12),
        ("credential_count", 123456),
        ("cookies", 456789),
        ("cookies", 123456789012345),
        ("cookies", 1000),
        ("cookies", -1),
        ("cookies", 3.5),
        ("cookies", "003"),
        ("authentication_result", "opaque_tok_9f8a7b6c"),
        ("authentication_result", {"value": "x"}),
    ):
      with self.subTest(redacted_dict=(key_name, bad_val)):
        self.assertEqual(
            scrub_sensitive_data({key_name: bad_val}),
            {key_name: "[REDACTED]"},
        )

    for key_name, ok_val in (
        ("cookies", 0),
        ("cookies", 3),
        ("cookies", 999),
        ("credential_count", 3),
        ("authentication_result", "FAILED"),
    ):
      self.assertEqual(
          scrub_sensitive_data({key_name: ok_val}), {key_name: ok_val}
      )
    self.assertEqual(scrub_sensitive_text("cookies=3"), "cookies=3")
    self.assertEqual(
        scrub_sensitive_text("credential_count=3"), "credential_count=3"
    )
    self.assertEqual(
        scrub_sensitive_text("authentication_result=failed"),
        "authentication_result=failed",
    )

    # 3. Next-line dotted and quoted KV headers.
    self.assertEqual(
        scrub_sensitive_text("authentication:\n  request.password: v_dot_nl"),
        "authentication:\n  request.password: [REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_text('password:\n"token": v_q_nl'),
        'password:\n"token": [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text('password:\n"my quoted secret"'),
        'password:\n"[REDACTED]"',
    )

    # 4. S3 flattener preserves safe scalars while redacting sensitive values.
    flat_ok = _flatten_structured_value(
        {
            "cookies": 3,
            "credential_count": 3,
            "authentication": "failed",
            "authentication_result": "FAILED",
        }
    )
    self.assertIn("cookies=3", flat_ok)
    self.assertIn("credential_count=3", flat_ok)
    self.assertIn("authentication=failed", flat_ok)
    self.assertIn("authentication_result=FAILED", flat_ok)

    s3_out = extract_s3_outcome_first(
        {
            "turns": [
                {
                    "events": [
                        {
                            "author": "customer_ops_agent",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "function_response": {
                                            "name": "auth_check",
                                            "response": {
                                                "cookies": 3,
                                                "credential_count": 3,
                                                "authentication": "failed",
                                                "authentication_result": (
                                                    "FAILED"
                                                ),
                                            },
                                        }
                                    },
                                    {
                                        "function_response": {
                                            "name": "auth_leak_check",
                                            "response": {
                                                "cookies": {
                                                    "sessionid": "s3_ck_sec"
                                                },
                                                "authentication_result": (
                                                    "s3_opaque_tok"
                                                ),
                                            },
                                        }
                                    },
                                ],
                            },
                        }
                    ]
                }
            ]
        }
    )
    self.assertIn("cookies=3", s3_out)
    self.assertIn("credential_count=3", s3_out)
    self.assertIn("authentication=failed", s3_out)
    self.assertIn("authentication_result=FAILED", s3_out)
    self.assertNotIn("s3_ck_sec", s3_out)
    self.assertNotIn("s3_opaque_tok", s3_out)

    # 5. Bytes count & auth-status scalars decode to str for JSON serialization.
    scrubbed_bytes = scrub_sensitive_data(
        {
            "cookies": b"3",
            "credential_count": b"5",
            "authentication": b"failed",
            "authentication_result": b"FAILED",
        }
    )
    serialized = json.dumps(scrubbed_bytes)
    self.assertEqual(
        json.loads(serialized),
        {
            "cookies": "3",
            "credential_count": "5",
            "authentication": "failed",
            "authentication_result": "FAILED",
        },
    )

    # 6. Free-text Cookie / Set-Cookie header masking.
    self.assertEqual(
        scrub_sensitive_text("Cookie: a=1; b=2"), "Cookie: [REDACTED]"
    )
    self.assertEqual(
        scrub_sensitive_text("Cookie: a=1; b=2 CARD_EXPIRED"),
        "Cookie: [REDACTED] CARD_EXPIRED",
    )
    self.assertEqual(
        scrub_sensitive_text("Set-Cookie: sid=abc; Path=/; HttpOnly"),
        "Set-Cookie: [REDACTED]",
    )
    self.assertEqual(scrub_sensitive_text("cookies: 3"), "cookies: 3")

  def test_token_aware_kv_scanner_perf_int_guard_and_cookie_headers(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Attribute access after brackets/parens or leading dot redacts cleanly.
    for sample, secret_val in (
        ("obj[0].password=supersecret", "supersecret"),
        ("get_auth().token=my_secret", "my_secret"),
        (".password=supersecret", "supersecret"),
    ):
      with self.subTest(dot_access=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 2. Quoted tokens with embedded KV or natural-language connectors.
    for sample, secret_val in (
        ('Field "password=my_secret_123" is invalid', "my_secret_123"),
        ('Check "password=my_secret_123": failed', "my_secret_123"),
        ("Error 'token=my_secret_123' is expired", "my_secret_123"),
        ('password:\n"secret_val" is bad', "secret_val"),
        (
            '"{\\"msg\\": \\"hello\\", \\"password\\": \\"my_real_pw_123\\"}": 1',
            "my_real_pw_123",
        ),
    ):
      with self.subTest(quoted_kv=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 3. Oversized digit strings on numeric-count keys never raise ValueError.
    digits_5000 = "1" * 5000
    self.assertEqual(
        scrub_sensitive_data({"cookies": digits_5000}),
        {"cookies": "[REDACTED]"},
    )
    out_digits = scrub_sensitive_text("cookies=" + digits_5000)
    self.assertNotIn(digits_5000, out_digits)
    self.assertEqual(out_digits, "cookies=[REDACTED]")

    # 4. Pathological quote/escape sequences run strictly in O(N) (< 1.0s).
    perf_cases = (
        ("edq_50k", r"\"" * 50_000, None),
        ("esq_50k", r"\'" * 50_000, None),
        ("unclosed_dq_5k_edq", '"hello ' + (r"\"a\" " * 5_000), None),
        ("edq_5k_with_tail", ('\\"a\\" ' * 5_000) + " password=END_S", "END_S"),
        ("edq_bs2_5k", '\\"a\\\\ ' * 5_000, None),
        ("edq_bs3_5k", r"\"" + (r"a\\\"" * 5_000), None),
    )
    for label, payload, secret_val in perf_cases:
      with self.subTest(perf_case=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{label} took {elapsed:.3f}s")
        if secret_val is not None:
          self.assertNotIn(secret_val, out)
          self.assertIn("[REDACTED]", out)

    # 5. Post-budget cross-field quotes, apostrophes, escaped inner quotes,
    #    and blank-line JSON values.
    pad_17k = "a" * 17_000
    post_budget_cases = (
        (
            "missing_pw_over_16k",
            f'{{"body": "{pad_17k}", "note": "Missing password:",'
            ' "api_key": "REAL_SECRET_LEAK"}',
            "REAL_SECRET_LEAK",
        ),
        (
            "missing_pw_after_33_objs",
            ('{"k":1} ' * 33)
            + '{"note": "Missing password:", "api_key": "REAL_SECRET_LEAK"}',
            "REAL_SECRET_LEAK",
        ),
        (
            "apostrophe_over_16k",
            f'{{"body": "{pad_17k}", "msg": "don\'t", "token": "abc\':def"}}',
            "abc':def",
        ),
        (
            "escaped_inner_quote_key",
            r"\"auth\\\"_result\": {\"v\": \"my_secret\"}",
            "my_secret",
        ),
        (
            "nl2_quoted_tail_over_16k",
            f'{{"body": "{pad_17k}", "password":\n\n"nl2_tail_secret"}}',
            "nl2_tail_secret",
        ),
    )
    for label, sample, secret_val in post_budget_cases:
      with self.subTest(post_budget=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 6. Quoted and comma-containing Cookie headers.
    for sample, secrets in (
        ('Cookie: a="foo"; session=secret_val', ("foo", "secret_val")),
        ('Cookie: a="secret_1"; b=secret_2', ("secret_1", "secret_2")),
        ("Cookie: prefs=1,2; session=secret_val", ("1,2", "secret_val")),
        ('{"msg": "Cookie: a=1; b=2"}', ("a=1", "b=2")),
    ):
      with self.subTest(cookie_hdr=sample):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        self.assertIn("Cookie: [REDACTED]", out)
    self.assertEqual(
        scrub_sensitive_text("Cookie: a=1; b=2 CARD_EXPIRED"),
        "Cookie: [REDACTED] CARD_EXPIRED",
    )
    self.assertEqual(scrub_sensitive_text("cookies: 3"), "cookies: 3")

  def test_dotted_path_perf_json_escapes_quoted_inner_kv_cookies_and_multiline(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "a" * 17_000

    # 1. Dotted-path O(N) perf with trailing secret redaction.
    dotted_out, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, ("a." * 25_000) + " password=END_S"
    )
    self.assertLess(elapsed, 5.0, f"dotted_path took {elapsed:.3f}s")
    self.assertNotIn("END_S", dotted_out)
    self.assertTrue(dotted_out.endswith(" password=[REDACTED]"))

    # 2. Post-budget JSON \t/\n escapes before anchor-bounded bare keys.
    for label, sample, secret_val in (
        (
            "json_tab_token",
            f'["{pad_17k}", "\\ttoken: secret_val_t"]',
            "secret_val_t",
        ),
        (
            "json_nl_token",
            f'["{pad_17k}", "Error:\\ntoken: secret_val_n"]',
            "secret_val_n",
        ),
        (
            "json_nl_auth",
            f'["{pad_17k}", "Error:\\nauth: secret_val_a"]',
            "secret_val_a",
        ),
        (
            "even_bs_token",
            r"foo\\token: secret_val_bs",
            "secret_val_bs",
        ),
    ):
      with self.subTest(json_escape_key=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
    # Even-backslash literal "\\ntoken" is not a \n escape before "token".
    self.assertEqual(
        scrub_sensitive_text(r"foo\\ntoken: benign_val"),
        r"foo\\ntoken: benign_val",
    )

    # 3. Quoted keys with inner KV and sensitive outer values.
    for label, sample, secret_val in (
        (
            "colon_space_key",
            f'{{"body":"{pad_17k}","request: password":"SECRET_1"}}',
            "SECRET_1",
        ),
        (
            "eq_key",
            f'{{"body":"{pad_17k}","user=password":"SECRET_2"}}',
            "SECRET_2",
        ),
        (
            "inner_kv_and_outer_val",
            f'{{"body":"{pad_17k}","password=1":"SECRET_3"}}',
            "SECRET_3",
        ),
        (
            "escaped_quote_colon_key",
            f'{{"body":"{pad_17k}","req\\"uest:password":"SECRET_4"}}',
            "SECRET_4",
        ),
        (
            "nextline_quoted_colon_key",
            'password:\n"request: token": SECRET_4B',
            "SECRET_4B",
        ),
    ):
      with self.subTest(quoted_outer=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    for label, sample in (
        ("colon_nospace_plain", 'Check "password:my_secret_123": failed'),
        ("colon_nospace_esc", r"Check \"password:my_secret_123\": failed"),
        ("eq_plain", 'Check "password=my_secret_123": failed'),
    ):
      with self.subTest(quoted_inner_only=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn("my_secret_123", out)
        self.assertIn("[REDACTED]", out)
        self.assertIn(": failed", out)

    # 4. Hardened Cookie headers (empty value/name, single & escaped quotes).
    for label, sample, secrets in (
        ("empty_val", "Cookie: a=; b=SECRET_5", ("SECRET_5",)),
        (
            "empty_name",
            "Cookie: =SECRET_6; b=SECRET_7",
            ("SECRET_6", "SECRET_7"),
        ),
        (
            "single_quoted",
            "Cookie: a='foo'; session=sq_ck_sec",
            ("foo", "sq_ck_sec"),
        ),
        (
            "json_escaped_dq",
            json.dumps(
                {"body": pad_17k, "msg": 'Cookie: a="secret_1"; b=secret_2'}
            ),
            ("secret_1", "secret_2"),
        ),
        (
            "json_triple_escaped_dq",
            json.dumps(
                {"body": pad_17k, "msg": r"Cookie: a=\"foo\"; b=SECRET_8"}
            ),
            ("foo", "SECRET_8"),
        ),
    ):
      with self.subTest(cookie_hardened=label):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        self.assertIn("Cookie: [REDACTED]", out)

    # Pathological unclosed escaped-quote backslash run in Cookie stays O(N).
    _, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, 'Cookie: a=\\"' + ("\\" * 20_000)
    )
    self.assertLess(elapsed, 5.0, f"cookie_backslash took {elapsed:.3f}s")

    # 5. RFC 8259 multiline / escaped-newline JSON connector before ":".
    for label, sample, secret_val in (
        (
            "literal_nl_conn",
            f'{{"body":"{pad_17k}","password"\n: "SECRET_9"}}',
            "SECRET_9",
        ),
        (
            "escaped_nl_conn",
            f'{{"body":"{pad_17k}","password"\\n: "SECRET_10"}}',
            "SECRET_10",
        ),
    ):
      with self.subTest(multiline_conn=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

  def test_dotted_keys_even_backslash_cookie_scanner_and_post_budget_json(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "a" * 17_000

    # 1. Dotted .token/.auth and digit-prefixed dotted keys (+ benign forms).
    for label, sample, secret_val in (
        ("user_token", "user.token=SECRET_UT", "SECRET_UT"),
        ("self_token", "self.token=SECRET", "SECRET"),
        ("client_auth", "client.auth=SECRET_CA", "SECRET_CA"),
        (
            "multiline_user_token",
            "password:\n  user.token: SECRET_NL_UT",
            "SECRET_NL_UT",
        ),
        ("digit_password", "1.password=SECRET_1PW", "SECRET_1PW"),
        ("zero_api_key", "0.api_key=SECRET", "SECRET"),
        ("ip_token", "127.0.0.1.token=SECRET_IP", "SECRET_IP"),
    ):
      with self.subTest(dotted_secret=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    for benign in (
        "usage.prompt.token=412",
        "prompt.token=412",
        "resp.auth_status=failed",
    ):
      with self.subTest(dotted_benign=benign):
        self.assertEqual(scrub_sensitive_text(benign), benign)

    # 2. O(N) perf (< 1.0s) for digit-dotted runs and malformed Cookie escapes.
    for label, payload, secret_val in (
        ("digit_dotted_25k", ("1." * 25_000) + " password=END_S", "END_S"),
        (
            "cookie_edq_10k",
            'Cookie: a=\\"' + (r"\"" * 10_000) + "; b=END_CK",
            "END_CK",
        ),
        ("cookie_bs_20k", 'Cookie: a=\\"' + ("\\" * 20_000), None),
    ):
      with self.subTest(perf=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{label} took {elapsed:.3f}s")
        if secret_val is not None:
          self.assertNotIn(secret_val, out)
          self.assertIn("[REDACTED]", out)

    # 3. Even-backslash \\" before quoted keys and unclosed JSON string values.
    bs2_out = scrub_sensitive_text(r'log: \"x\\" \"password\": \"SECRET_BS2\"')
    self.assertNotIn("SECRET_BS2", bs2_out)
    self.assertIn("[REDACTED]", bs2_out)

    for label, sample in (
        (
            "short_json",
            '{"msg": "password: \\"unclosed\\\\", "error_code": "CARD_EXPIRED"}',
        ),
        (
            "post_budget_json",
            f'{{"body": "{pad_17k}", "msg": "password: \\"unclosed\\\\",'
            ' "error_code": "CARD_EXPIRED"}',
        ),
        (
            "multiline_post_budget_json",
            f'{{"body": "{pad_17k}", "msg": "err\npassword: \\"unclosed\\\\",'
            ' "error_code": "CARD_EXPIRED"}',
        ),
    ):
      with self.subTest(even_bs_unclosed=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn("unclosed", out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("CARD_EXPIRED", out)

    # 4. Malformed and inner-escaped Cookie headers.
    for label, sample, secrets in (
        (
            "unclosed_single",
            'Cookie: session="unclosed_secret_1',
            ("unclosed_secret_1",),
        ),
        (
            "unclosed_second",
            'Cookie: a=1; b="unclosed_secret_2',
            ("unclosed_secret_2",),
        ),
        (
            "json_inner_escaped_dq",
            json.dumps(
                {"body": pad_17k, "msg": r'Cookie: a="x\"y"; b=SECRET_EQ'}
            ),
            ("SECRET_EQ", r"x\\\"y"),
        ),
    ):
      with self.subTest(cookie_edge=label):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        self.assertIn("Cookie: [REDACTED]", out)

    # 5. Post-budget JSON is/are escapes and JSON object-key numeric scalar.
    for label, sample, secret_val in (
        (
            "json_is_nl",
            f'["{pad_17k}", "password is\\nsecret"]',
            "secret",
        ),
        (
            "json_tab_is_colon",
            f'["{pad_17k}", "password\\tis: secret"]',
            "secret",
        ),
        (
            "json_obj_key_numeric",
            f'{{"body": "{pad_17k}", "password=1": 234567}}',
            "234567",
        ),
    ):
      with self.subTest(post_budget_r9=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    for sample, secret_val, suffix in (
        ('Check "password=my_secret_123": failed', "my_secret_123", ": failed"),
        ('Check "auth=123": failed', "123", ": failed"),
        ('Error "user: token=abc": timed_out', "abc", ": timed_out"),
    ):
      with self.subTest(preserve_suffix=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        self.assertTrue(out.endswith(suffix))

  def test_json_escape_boundaries_cookie_routing_dotted_keys_and_stray_quotes(
      self,
  ) -> None:
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "a" * 17_000

    # 1. Bare KV values and Cookie headers stop before JSON-escaped \t/\r/\n.
    for label, sample, secrets, must_keep in (
        (
            "bare_nl_next_kv",
            json.dumps(
                {"body": pad_17k, "msg": "password: SECRET_1\ntoken: SECRET_2"}
            ),
            ("SECRET_1", "SECRET_2"),
            (),
        ),
        (
            "bare_tab_next_kv",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": "password: SECRET_T1\ttoken: SECRET_T2",
                }
            ),
            ("SECRET_T1", "SECRET_T2"),
            (),
        ),
        (
            "cookie_nl_next_kv",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": "Cookie: a=1; b=2\ntoken: SECRET_CK",
                }
            ),
            ("a=1", "b=2", "SECRET_CK"),
            (),
        ),
        (
            "bare_nl_preserve_error",
            json.dumps(
                {"body": pad_17k, "msg": "password: SECRET_1\nCARD_EXPIRED"}
            ),
            ("SECRET_1",),
            ("CARD_EXPIRED",),
        ),
    ):
      with self.subTest(json_esc_stop=label):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        for keep in must_keep:
          self.assertIn(keep, out)
        self.assertIn("[REDACTED]", out)

    # 2. Cookie header routing, semicolons, escaped quotes, Expires, and commas.
    self.assertEqual(
        scrub_sensitive_text('{"cookies": 3, "status": "ok"}'),
        '{"cookies": 3, "status": "ok"}',
    )
    post_budget_cookies = json.dumps(
        {"body": pad_17k, "cookies": 3, "status": "ok"}
    )
    self.assertIn(
        '"cookies": 3, "status": "ok"',
        scrub_sensitive_text(post_budget_cookies),
    )
    self.assertEqual(
        scrub_sensitive_text("cookies: 3,token: SECRET_VAL"),
        "cookies: 3,token: [REDACTED]",
    )
    self.assertEqual(scrub_sensitive_text("Cookie: ;;;"), "Cookie: ;;;")

    for label, sample, secrets, must_keep in (
        (
            "cookie_comma_kv",
            "Cookie: sid=abc,token: SECRET_VAL",
            ("sid=abc", "SECRET_VAL"),
            (),
        ),
        (
            "cookie_leading_semi",
            "Cookie: ; b=SECRET_LSEMI",
            ("SECRET_LSEMI",),
            (),
        ),
        (
            "cookie_double_semi",
            "Cookie: a=1;; b=SECRET_DSEMI",
            ("SECRET_DSEMI",),
            (),
        ),
        (
            "cookie_escaped_sq_raw",
            r"Cookie: a=\'foo\'; b=SECRET_SQ\nstatus=200",
            ("foo", "SECRET_SQ"),
            ("status=200",),
        ),
        (
            "cookie_escaped_sq_nl",
            "Cookie: a=\\'foo\\'; b=SECRET_SQ\nstatus=200",
            ("foo", "SECRET_SQ"),
            ("status=200",),
        ),
        (
            "cookie_json_esc_sq_17k",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": r"Cookie: a=\'foo\'; b=SECRET_JSQ",
                    "error_code": "CARD_EXPIRED",
                }
            ),
            ("SECRET_JSQ",),
            ("CARD_EXPIRED",),
        ),
        (
            "cookie_json_esc_sq_unclosed_17k",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": r"Cookie: a=\'unclosed_sq",
                    "error_code": "CARD_EXPIRED",
                }
            ),
            ("unclosed_sq",),
            ("CARD_EXPIRED",),
        ),
        (
            "cookie_py_dict_trailing_even_bs",
            r"{'msg': 'Cookie: a=\\', 'error_code': 'CARD_EXPIRED'}",
            ("a=\\\\",),
            ("'error_code': 'CARD_EXPIRED'",),
        ),
        (
            "cookie_py_dict_trailing_single_bs",
            "{'msg': 'Cookie: a=\\', 'error_code': 'CARD_EXPIRED'}",
            (),
            ("'error_code': 'CARD_EXPIRED'",),
        ),
        (
            "cookie_url_colon",
            "Cookie: next=https://a.com/x; sid=SECRET_URL",
            ("https://a.com/x", "SECRET_URL"),
            (),
        ),
        (
            "set_cookie_expires_then_sid",
            (
                "Set-Cookie: a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT;"
                " sid=SECRET_AFTER_EXP"
            ),
            ("a=1", "SECRET_AFTER_EXP"),
            (),
        ),
        (
            "set_cookie_expires_preserve_err",
            (
                "Set-Cookie: a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT"
                " CARD_EXPIRED"
            ),
            ("a=1",),
            ("CARD_EXPIRED",),
        ),
        (
            "cookie_comma_value",
            "Cookie: prefs=1,2; session=secret_val",
            ("1,2", "secret_val"),
            (),
        ),
    ):
      with self.subTest(cookie_fix=label):
        out = scrub_sensitive_text(sample)
        for sec in secrets:
          self.assertNotIn(sec, out)
        for keep in must_keep:
          self.assertIn(keep, out)
        self.assertIn("[REDACTED]", out)

    semi_out, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, "Cookie: " + (";" * 50_000) + " b=END_CK4"
    )
    self.assertLess(elapsed, 5.0, f"cookie_semicolon took {elapsed:.3f}s")
    self.assertNotIn("END_CK4", semi_out)
    self.assertIn("[REDACTED]", semi_out)

    comma_out, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, "Cookie: a=1" + (",x" * 20_000)
    )
    self.assertLess(elapsed, 5.0, f"cookie_comma took {elapsed:.3f}s")
    self.assertEqual(comma_out, "Cookie: [REDACTED]")

    # 3. Shared dotted-segment matching in is_sensitive_key (dict & text).
    self.assertTrue(is_sensitive_key("user.token"))
    self.assertTrue(is_sensitive_key("127.0.0.1.token"))
    self.assertFalse(is_sensitive_key("usage.prompt.token"))
    self.assertFalse(is_sensitive_key("prompt.token"))
    self.assertFalse(is_sensitive_key("resp.auth_status"))

    self.assertEqual(
        scrub_sensitive_data({"user.token": "SECRET"}),
        {"user.token": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"127.0.0.1.token": "SECRET"}),
        {"127.0.0.1.token": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data(
            {
                "usage.prompt.token": 412,
                "prompt.token": 18,
                "resp.auth_status": "failed",
                "token_count": 1500,
                "token_type": "bearer",
            }
        ),
        {
            "usage.prompt.token": 412,
            "prompt.token": 18,
            "resp.auth_status": "failed",
            "token_count": 1500,
            "token_type": "bearer",
        },
    )
    for label, sample in (
        ("json_user_token", '{"user.token": "SECRET"}'),
        ("quoted_user_token", '"user.token": "SECRET"'),
        (
            "post_budget_user_token",
            json.dumps({"body": pad_17k, "user.token": "SECRET"}),
        ),
    ):
      with self.subTest(dotted_text=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn("SECRET", out)
        self.assertIn("[REDACTED]", out)

    # 4. Unmatched same-line quotes & \" do not hijack following quoted KV keys.
    for label, sample, secret_val in (
        (
            "stray_plain_dq",
            'log: "oops "password": "SECRET_STRAY_Q"',
            "SECRET_STRAY_Q",
        ),
        (
            "stray_json_3bs",
            json.dumps(
                {"body": pad_17k, "msg": 'x\\" "password": "SECRET_3BS"'}
            ),
            "SECRET_3BS",
        ),
        (
            "stray_json_4bs",
            json.dumps(
                {"body": pad_17k, "msg": 'x\\\\" "password": "SECRET_4BS"'}
            ),
            "SECRET_4BS",
        ),
        (
            "stray_raw_2bs",
            'x\\\\" "password": "SECRET_4BS_RAW"',
            "SECRET_4BS_RAW",
        ),
    ):
      with self.subTest(stray_quote=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 5. Indented post-budget JSON & start-of-line / next-line quoted KV keys.
    for label, sample, secret_val in (
        (
            "indented_post_budget_json",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps({"password=1": 234567}, indent=2),
                }
            ),
            "234567",
        ),
        (
            "yaml_newline_quoted_key",
            'a: 1\n"password=1": SECRET_YAML_BARE',
            "SECRET_YAML_BARE",
        ),
        (
            "start_of_text_quoted_key",
            '"password=1": SECRET_TOP_BARE',
            "SECRET_TOP_BARE",
        ),
        (
            "nextline_quoted_password_eq",
            'password:\n"password=1": SECRET_OUTER',
            "SECRET_OUTER",
        ),
        (
            "nextline_quoted_token_eq",
            'password:\n"token=1": SECRET_NL_TK',
            "SECRET_NL_TK",
        ),
    ):
      with self.subTest(quoted_boundary=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    for sample, secret_val, suffix in (
        ('Check "password=my_secret_123": failed', "my_secret_123", ": failed"),
        ('Check "auth=123": failed', "123", ": failed"),
        ('Error "user: token=abc": timed_out', "abc", ": timed_out"),
    ):
      with self.subTest(control_suffix=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        self.assertTrue(out.endswith(suffix))

  def test_quote_hijack_guards_quoted_is_are_3bs_cookies_and_hot_path_perf(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "a" * 17_000

    # 1. Empty/stray-quote hijack guards.
    for label, sample, secret_val in (
        (
            "json_pw_stray_dq",
            json.dumps(
                {"body": pad_17k, "msg": 'password=", "token": "SECRET_LEAK"'}
            ),
            "SECRET_LEAK",
        ),
        (
            "json_cookie_stray_dq",
            json.dumps(
                {"body": pad_17k, "msg": 'Cookie: a=", "token": "SECRET_LEAK"'}
            ),
            "SECRET_LEAK",
        ),
        (
            "multiline_pw_stray_dq",
            'note: "Error\nMissing password:", "api_key": "REAL_SECRET_LEAK"',
            "REAL_SECRET_LEAK",
        ),
        (
            "multiline_cookie_stray_dq",
            'note: "Error\nCookie: a=", "api_key": "REAL_SECRET_LEAK"',
            "REAL_SECRET_LEAK",
        ),
        (
            "multiline_cookie_py_dict_bs",
            "{'msg': 'Error\nCookie: a=\\\\' , 'api_key': 'REAL_SECRET_LEAK'}",
            "REAL_SECRET_LEAK",
        ),
    ):
      with self.subTest(quote_hijack=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 2. Quoted is/are connectors + benign control.
    for label, sample, secret_val in (
        ("quoted_dq_is", '"password" is supersecret', "supersecret"),
        (
            "quoted_sq_is_colon",
            "'api_key' is: my_api_secret_val",
            "my_api_secret_val",
        ),
        (
            "quoted_dq_are",
            '"credentials" are my_secret_creds',
            "my_secret_creds",
        ),
        (
            "escaped_dq_is",
            r"\"password\" is \"supersecret\"",
            "supersecret",
        ),
    ):
      with self.subTest(quoted_is_are=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    benign_ctrl = scrub_sensitive_text(
        'Field "password=my_secret_123" is invalid'
    )
    self.assertNotIn("my_secret_123", benign_ctrl)
    self.assertIn("[REDACTED]", benign_ctrl)
    self.assertIn(" is invalid", benign_ctrl)

    # 3. Double/triple-escaped \\" (bs=3) KV tokens.
    for label, sample, secret_val in (
        (
            "json_esc_in_msg",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": r"\"password\": \"SECRET_ESC_IN_MSG\"",
                }
            ),
            "SECRET_ESC_IN_MSG",
        ),
        (
            "raw_3bs",
            r"\\\"password\\\": \\\"SECRET_RAW_3BS\\\"",
            "SECRET_RAW_3BS",
        ),
        (
            "triple_nested_json",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps(
                        {"nested": json.dumps({"password": "SECRET_3X_JSON"})}
                    ),
                }
            ),
            "SECRET_3X_JSON",
        ),
    ):
      with self.subTest(triple_escaped_kv=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 4. Unclosed cookie quotes with spaces + comma-folded Set-Cookie.
    for label, sample, secret_val, must_keep in (
        (
            "unclosed_dq_cookie_space",
            'Cookie: a="foo bar; b=SECRET_SPACE_UNCLOSED\nstatus=ok',
            "SECRET_SPACE_UNCLOSED",
            "status=ok",
        ),
        (
            "unclosed_sq_cookie_space",
            "Cookie: a='foo bar; b=SECRET_SQ_SPACE_UNCLOSED\nstatus=ok",
            "SECRET_SQ_SPACE_UNCLOSED",
            "status=ok",
        ),
        (
            "comma_folded_set_cookie",
            "Set-Cookie: a=1; Path=/, b=SECRET_FOLDED",
            "SECRET_FOLDED",
            "",
        ),
    ):
      with self.subTest(cookie_edge=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    # 5. is_sensitive_key non-dot separators, password.prompt.token, and
    #    next-line multi-word header preservation.
    self.assertEqual(
        scrub_sensitive_data({"password.prompt.token": "SECRET_PPT"}),
        {"password.prompt.token": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"user/token": "SECRET_SLASH"}),
        {"user/token": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"user: token": "SECRET_COLON"}),
        {"user: token": "[REDACTED]"},
    )
    for label, sample, secret_val in (
        ("quoted_colon_sep", '"user: token": "SECRET_QCOLON"', "SECRET_QCOLON"),
        ("quoted_slash_sep", '"user/token": "SECRET_JSLASH"', "SECRET_JSLASH"),
    ):
      with self.subTest(non_dot_sep=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
    self.assertEqual(
        scrub_sensitive_text("password:\n  api key: SECRET_1"),
        "password:\n  api key: [REDACTED]",
    )

    # 6. Hot-path performance.
    perf_out, elapsed = _timed_scrub_median_sec(
        scrub_sensitive_text, ("x code=1 " * 25_000) + "password=tail7"
    )
    self.assertLess(elapsed, 5.0, f"hot_path took {elapsed:.3f}s")
    self.assertNotIn("tail7", perf_out)
    self.assertIn("[REDACTED]", perf_out)

  def test_stray_quote_kv_values_depth2_escapes_cookie_kv_boundaries_and_3bs_routing(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "a" * 17_000

    # 1. Stray quotes before quoted KV values & Cookie values.
    for label, sample, secret_val in (
        (
            "stray_dq_before_pw",
            'x" password="MY_REAL_SECRET"',
            "MY_REAL_SECRET",
        ),
        (
            "stray_dq_sentence_pw",
            'note: "user said "hello" and password="MY_REAL_SECRET"',
            "MY_REAL_SECRET",
        ),
        (
            "stray_sq_before_token",
            "err='bad, token='MY_SECRET_TOKEN'",
            "MY_SECRET_TOKEN",
        ),
        (
            "json_stray_dq_pw",
            json.dumps({"msg": 'err="bad, password="MY_REAL_SECRET"'}),
            "MY_REAL_SECRET",
        ),
        (
            "json_17k_stray_dq_pw",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": 'err="bad, password="MY_REAL_SECRET"',
                }
            ),
            "MY_REAL_SECRET",
        ),
        (
            "escaped_stray_dq_pw",
            r"x\" password=\"MY_REAL_SECRET\"",
            "MY_REAL_SECRET",
        ),
        (
            "stray_dq_cookie_sid",
            'log: "oops, Cookie: a=1; sid="SECRET_COOKIE"',
            "SECRET_COOKIE",
        ),
    ):
      with self.subTest(stray_quote_kv=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    benign_json_out = scrub_sensitive_text(
        '{"note": "Missing password:", "error_code": "CARD_EXPIRED"}'
    )
    self.assertIn("CARD_EXPIRED", benign_json_out)

    _, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, '"a="' * 20_000)
    self.assertLess(elapsed, 5.0, f"quoted_eq took {elapsed:.3f}s")

    # 2. Depth-2 escaped-quote period (_escaped_quote_mod_and_period).
    for label, sample, secret_val in (
        (
            "depth2_value_embedded_quote",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps(
                        {"nested": json.dumps({"password": 'ab"SECRET_TAIL'})}
                    ),
                }
            ),
            "SECRET_TAIL",
        ),
        (
            "depth2_key_embedded_quote",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps(
                        {"nested": json.dumps({'password"1': "SECRET_VAL"})}
                    ),
                }
            ),
            "SECRET_VAL",
        ),
        (
            "depth1_5bs_prefix_pw",
            json.dumps(
                {"body": pad_17k, "msg": r'foo\\"password": "SECRET_L5"'}
            ),
            "SECRET_L5",
        ),
    ):
      with self.subTest(depth2_escape=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 3. Cookie semicolon KV connector boundaries & opaque colon token.
    for label, sample in (
        ("cookie_semi_token_colon", "Cookie: a=1; token: SECRET_VAL"),
        ("cookie_semi_pw_colon", "Cookie: a=1; password: SECRET_VAL"),
        ("cookie_semi_pw_spaced_eq", "Cookie: a=1; password = SECRET_VAL"),
        ("cookie_semi_pw_is", "Cookie: a=1; password is SECRET_VAL"),
    ):
      with self.subTest(cookie_kv_boundary=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn("SECRET_VAL", out)
        self.assertIn("[REDACTED]", out)

    cookies_count_out = scrub_sensitive_text("cookies: 3; token: SECRET_VAL")
    self.assertIn("cookies: 3", cookies_count_out)
    self.assertNotIn("SECRET_VAL", cookies_count_out)
    self.assertIn("[REDACTED]", cookies_count_out)

    self.assertEqual(
        scrub_sensitive_text("Cookie: sess:opaque_secret_val"),
        "Cookie: [REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_text("Set-Cookie: sid=abc; Path=/; HttpOnly"),
        "Set-Cookie: [REDACTED]",
    )

    # 4. Multi-backslash escaped-quote routing in _try_redact_sensitive_kv.
    for label, sample, secret_val in (
        (
            "json_17k_cookie_1bs",
            json.dumps({"body": pad_17k, "msg": r'Cookie: "secret_val"'}),
            "secret_val",
        ),
        (
            "json_17k_cookie_3bs",
            json.dumps({"body": pad_17k, "msg": r"Cookie: \"secret_val\""}),
            "secret_val",
        ),
        ("raw_cookie_1bs", r"Cookie: \"secret_val\"", "secret_val"),
        ("raw_cookie_3bs", r"Cookie: \\\"secret_val\\\"", "secret_val"),
        ("pw_nl2_1bs", "password:\n\n" + r"\"nl2_secret\"", "nl2_secret"),
        ("pw_nl2_3bs", "password:\n\n" + r"\\\"nl2_secret\\\"", "nl2_secret"),
        (
            "json_17k_pw_nl2_1bs",
            json.dumps(
                {"body": pad_17k, "msg": "password:\n\n" + r'"nl2_secret"'}
            ),
            "nl2_secret",
        ),
        (
            "json_17k_pw_nl2_3bs",
            json.dumps(
                {"body": pad_17k, "msg": "password:\n\n" + r"\"nl2_secret\""}
            ),
            "nl2_secret",
        ),
    ):
      with self.subTest(multi_bs_routing=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 5. Stray quote before quoted sensitive key with `is`.
    for label, sample, secret_val in (
        (
            "stray_dq_quoted_pw_is",
            'log: "oops "password" is supersecret',
            "supersecret",
        ),
        (
            "json_17k_stray_dq_quoted_token_is",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": 'password=", "token" is "SECRET_LEAK_IS"',
                }
            ),
            "SECRET_LEAK_IS",
        ),
    ):
      with self.subTest(stray_quote_key_is=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    self.assertEqual(
        scrub_sensitive_text('He said "hello" is a greeting'),
        'He said "hello" is a greeting',
    )

  def test_quote_kv_false_positive_nested_json_escapes_unicode_and_nl_quoted_is(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_17k = "x" * 17000

    # 1. Balanced quotes before `:en` / `=en` / `: auth failed`.
    for label, sample, secret_val in (
        (
            "cookie_colon_en",
            'Cookie: a="foo"; prefs=":en"; sid=REAL_SESSION_SECRET',
            "REAL_SESSION_SECRET",
        ),
        (
            "cookie_eq_en",
            'Cookie: a="foo"; prefs="=en"; sid=REAL_SESSION_SECRET',
            "REAL_SESSION_SECRET",
        ),
        (
            "escaped_cookie_colon_en",
            r"Cookie: a=\"foo\"; prefs=\":en\"; sid=REAL_SESSION_SECRET",
            "REAL_SESSION_SECRET",
        ),
    ):
      with self.subTest(balanced_quote_before_connector=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    self.assertEqual(
        scrub_sensitive_text('password="!@#$%^" msg=": auth failed"'),
        'password="[REDACTED]" msg=": auth failed"',
    )
    self.assertEqual(
        scrub_sensitive_text('password="my_secret_pw" msg=": auth failed"'),
        'password="[REDACTED]" msg=": auth failed"',
    )

    # 2. Post-budget nested JSON `\\t`/`\\n` and `\uXXXX` escapes.
    for label, sample, secrets in (
        (
            "nested_json_list_tab",
            json.dumps(
                {"body": pad_17k, "msg": json.dumps(["password:\t secret_tab"])}
            ),
            ("secret_tab",),
        ),
        (
            "nested_json_dict_nl_two_secrets",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps({"err": "password: s1\ntoken: s2"}),
                }
            ),
            ("s1", "s2"),
        ),
        (
            "nested_json_dict_nl_second_line_token",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": json.dumps({"err": "login failed\ntoken: s2"}),
                }
            ),
            ("s2",),
        ),
        (
            "unicode_escaped_key",
            f'{{"body": "{pad_17k}", "err": "\\u0070assword: secret_val"}}',
            ("secret_val",),
        ),
        (
            "unicode_escaped_colon",
            f'{{"body": "{pad_17k}", "err": "password\\u003a secret_val"}}',
            ("secret_val",),
        ),
    ):
      with self.subTest(post_budget_nested_or_unicode=label):
        out = scrub_sensitive_text(sample)
        for secret_val in secrets:
          self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 3. Next-line quoted `is`/`are` headers.
    self.assertEqual(
        scrub_sensitive_text('password:\n"token" is secret_val'),
        'password:\n"token" is [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text('password:\n"cookies" are secret_val'),
        'password:\n"cookies" are [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text('password:\n"secret_val" is bad'),
        'password:\n"[REDACTED]" is bad',
    )

    # 4. Balanced `msg="password=" password="END_S"`.
    self.assertEqual(
        scrub_sensitive_text('msg="password=" password="END_S"'),
        'msg="password=" password="[REDACTED]"',
    )

    # 5. Oversized (>16 KiB) JSON string literals still unescape cleanly.
    for label, sample, secrets in (
        (
            "oversized_nested_list_tab",
            json.dumps(
                {"msg": json.dumps(["a" * 17_000, "password:\t secret_tab"])}
            ),
            ("secret_tab",),
        ),
        (
            "oversized_nested_dict_nl",
            json.dumps(
                {
                    "msg": json.dumps(
                        {"body": "a" * 17_000, "err": "password: s1\ntoken: s2"}
                    )
                }
            ),
            ("s1", "s2"),
        ),
        (
            "oversized_nested_cookie_nl",
            json.dumps(
                {
                    "msg": json.dumps(
                        {
                            "body": "a" * 17_000,
                            "err": "Cookie: a=1; b=2\ntoken: SECRET_CK",
                        }
                    )
                }
            ),
            ("SECRET_CK",),
        ),
        (
            "oversized_unicode_escaped_key",
            '{"msg": "' + ("a" * 17_000) + ' \\u0070assword: secret_val"}',
            ("secret_val",),
        ),
        (
            "oversized_triple_nested_indented",
            json.dumps(
                {
                    "outer": json.dumps(
                        {
                            "msg": json.dumps(
                                {"body": "a" * 17_000, "password=1": 234567},
                                indent=2,
                            )
                        }
                    )
                }
            ),
            ("234567",),
        ),
    ):
      with self.subTest(oversized_json_string=label):
        out = scrub_sensitive_text(sample)
        for secret_val in secrets:
          self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    # 6. Truncated/multiline Branch B JSON escapes, _inspect_quoted_kv_token,
    #    and unclosed ASCII unicode escapes.
    for label, sample, secret_val, must_keep in (
        (
            "truncated_nested_dict_tab",
            json.dumps({"msg": json.dumps({"err": "password:\t SECRET_TTAB"})})[
                :-3
            ],
            "SECRET_TTAB",
            "",
        ),
        (
            "truncated_nested_list_nl",
            json.dumps(
                {"msg": json.dumps(["a" * 100, "password:\n SECRET_ANL"])}
            )[:-3],
            "SECRET_ANL",
            "",
        ),
        (
            "truncated_nested_unicode",
            json.dumps({"msg": '{"err": "\\u0070assword: SECRET_DTU"}'})[:-3],
            "SECRET_DTU",
            "",
        ),
        (
            "branch_b_escaped_tab",
            r"[\"password:\\t SECRET_VALUE\"]",
            "SECRET_VALUE",
            "",
        ),
        (
            "branch_b_escaped_unicode",
            r"[\"\\u0070assword: SECRET_U\"]",
            "SECRET_U",
            "",
        ),
        (
            "multiline_unicode_escape",
            '{"msg": "line1\n\\u0070assword: SECRET_MLU"}',
            "SECRET_MLU",
            "",
        ),
        (
            "unclosed_unicode_escape",
            '{"msg": "err \\u0070assword: SECRET_TUU',
            "SECRET_TUU",
            "",
        ),
        (
            "quoted_is_nested_json_tab",
            "Payload "
            + json.dumps(json.dumps({"err": "password:\t SECRET_QTAB"}))
            + " is invalid",
            "SECRET_QTAB",
            " is invalid",
        ),
        (
            "quoted_is_unicode_kv",
            'Field "\\u0070assword=SECRET_QUIS" is invalid',
            "SECRET_QUIS",
            " is invalid",
        ),
        (
            "quoted_colon_nested_json_tab",
            '"{\\"err\\": \\"password:\\\\t SECRET_VALUE\\"}": ok',
            "SECRET_VALUE",
            "",
        ),
        (
            "prose_quoted_colon_nested_json_tab",
            'Log "{\\"err\\": \\"password:\\\\t SECRET_VALUE\\"}": ok',
            "SECRET_VALUE",
            ": ok",
        ),
    ):
      with self.subTest(unified_json_decode=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    self.assertEqual(
        scrub_sensitive_text('{"msg": "benign \\u0041"}'),
        '{"msg": "benign \\u0041"}',
    )

    # 7. Opaque Cookie tokens before is/are/:/=, post-budget _SECRET_RULES
    #    escapes, and truncated/3bs whitespace.
    for sample, expected in (
        (
            "Cookie: sess_9f8a7b6c1234 is expired",
            "Cookie: [REDACTED] is expired",
        ),
        (
            "Set-Cookie: c9f8a7b6c5d4 is rejected",
            "Set-Cookie: [REDACTED] is rejected",
        ),
        (
            "Cookie: c9f8a7b6c5d4: rejected",
            "Cookie: [REDACTED]: rejected",
        ),
        (
            "Cookie: c9f8a7b6c5d4 : rejected",
            "Cookie: [REDACTED] : rejected",
        ),
        (
            "Cookie: c9f8a7b6c5d4 = rejected",
            "Cookie: [REDACTED] = rejected",
        ),
        (
            "Cookies: tok1_tok2 are invalid",
            "Cookies: [REDACTED] are invalid",
        ),
    ):
      with self.subTest(opaque_cookie_connector=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    cookie_nested_key_out = scrub_sensitive_text("Cookie: token: SECRET_VAL")
    self.assertNotIn("SECRET_VAL", cookie_nested_key_out)
    self.assertIn("Cookie: token:", cookie_nested_key_out)
    self.assertIn("[REDACTED]", cookie_nested_key_out)

    for label, sample, secret_val in (
        (
            "post_budget_bearer_tab",
            json.dumps({"body": pad_17k, "msg": "Bearer\tmy_secret_token_99"}),
            "my_secret_token_99",
        ),
        (
            "post_budget_bearer_nl",
            json.dumps({"body": pad_17k, "msg": "Bearer\nmy_secret_token_nl"}),
            "my_secret_token_nl",
        ),
        (
            "post_budget_auth_bearer_sk",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": "Authorization\nBearer sk_live_1234567890abcdef",
                }
            ),
            "sk_live_1234567890abcdef",
        ),
        (
            "post_budget_basic_tab",
            json.dumps({"body": pad_17k, "msg": "Basic\tdXNlcjpwYXNz"}),
            "dXNlcjpwYXNz",
        ),
        (
            "post_budget_aiza_tab",
            json.dumps(
                {
                    "body": pad_17k,
                    "msg": "x\tAIzaSyDUMMYKEY12345678901234567890",
                }
            ),
            "AIzaSyDUMMYKEY12345678901234567890",
        ),
    ):
      with self.subTest(post_budget_secret_rule=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)

    for label, sample, secret_val, must_keep in (
        (
            "truncated_5_nested_tab",
            json.dumps(
                {"msg": json.dumps({"err": "password:\t SECRET_TTAB_5"})}
            )[:-5],
            "SECRET_TTAB_5",
            "",
        ),
        (
            "truncated_5_nested_nl",
            json.dumps(
                {"msg": json.dumps({"err": "password:\n SECRET_TNL_5"})}
            )[:-5],
            "SECRET_TNL_5",
            "",
        ),
        (
            "lead_bs_3_double_escaped_tab",
            r"[\\\"password:\\\\t SECRET_3BS\\\"]",
            "SECRET_3BS",
            "",
        ),
        (
            "truncated_5_triple_nested_tab",
            json.dumps(
                {
                    "outer": json.dumps(
                        {"inner": json.dumps({"err": "password:\t SECRET_T3X"})}
                    )
                }
            )[:-5],
            "SECRET_T3X",
            "",
        ),
        (
            "unclosed_escaped_dq_preserves_error_code",
            '{"body": "'
            + pad_17k
            + '", "msg": "err\npassword: \\"unclosed", "error_code": "CARD_EXPIRED"}',
            "unclosed",
            '"error_code": "CARD_EXPIRED"',
        ),
    ):
      with self.subTest(truncated_or_3bs_or_unclosed=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

  def test_post_budget_nl_json_scalars_mismatched_quotes_path_headers_and_linear_unescape(
      self,
  ) -> None:
    import time  # noqa: PLC0415

    from analytics.trajectory_extractor import _is_likely_url_hostname  # noqa: PLC0415
    from analytics.trajectory_extractor import _is_valid_dns_host_syntax
    from analytics.trajectory_extractor import _unescape_safe_ascii_unicode_escapes
    from analytics.trajectory_extractor import extract_s3_outcome_first
    from analytics.trajectory_extractor import scrub_sensitive_data
    from analytics.trajectory_extractor import scrub_sensitive_text

    budget_prefix = '{"ok":1} ' * 32

    # 1. Post-budget JSON tail unquoted scalars after blank lines.
    post_budget_payload = (
        budget_prefix + '{"password":\n\n 493826,"error_code":"CARD_EXPIRED"}'
    )
    for label, sample, secret_val, must_keep in (
        (
            "post_budget_json_nl_int",
            post_budget_payload,
            "493826",
            "CARD_EXPIRED",
        ),
        (
            "post_budget_json_nl_neg_sci",
            budget_prefix
            + '{"password":\n\n -493826.5e-2,"error_code":"CARD_EXPIRED"}',
            "493826.5e-2",
            "CARD_EXPIRED",
        ),
        (
            "post_budget_json_escaped_nl_int",
            budget_prefix
            + r'{"password":\n\n 493826,"error_code":"CARD_EXPIRED"}',
            "493826",
            "CARD_EXPIRED",
        ),
        (
            "escaped_dq_nl_int",
            r"\"password\":" + "\n\n 493826",
            "493826",
            "",
        ),
        (
            "standalone_dq_nl_int",
            '"password":\n\n 493826',
            "493826",
            "",
        ),
        (
            "post_budget_unsafe_cookies_count",
            budget_prefix
            + '{"cookies":\n\n 493826,"error_code":"CARD_EXPIRED"}',
            "493826",
            "CARD_EXPIRED",
        ),
    ):
      with self.subTest(post_budget_json_nl_scalar=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    safe_cookies_out = scrub_sensitive_text(
        budget_prefix + '{"cookies":\n\n 3,"error_code":"CARD_EXPIRED"}'
    )
    self.assertIn('"cookies":\n\n 3', safe_cookies_out)
    self.assertIn("CARD_EXPIRED", safe_cookies_out)
    self.assertNotIn("[REDACTED]", safe_cookies_out)

    for prose_sample in (
        "password:\n\nERROR: CARD_EXPIRED",
        'Field "password":\n\nERROR: CARD_EXPIRED',
        'Field "password" is:\n\n 493826',
    ):
      with self.subTest(prose_nl_preserved=prose_sample):
        self.assertEqual(scrub_sensitive_text(prose_sample), prose_sample)

    s3_trace = {
        "turns": [
            {
                "turn_index": 0,
                "turn_id": "inv_post_budget_nl",
                "events": [
                    {
                        "author": "customer_ops_agent",
                        "content": {
                            "role": "model",
                            "parts": [{"text": post_budget_payload}],
                        },
                    }
                ],
            }
        ]
    }
    s3_text = extract_s3_outcome_first(
        s3_trace,
        metrics={"error_summary": post_budget_payload},
    )
    self.assertNotIn("493826", s3_text)
    self.assertIn("CARD_EXPIRED", s3_text)
    self.assertIn("[REDACTED]", s3_text)

    # 2. Escaped opening quote and mismatched quote-key recovery.
    for label, sample, secret_val, must_keep in (
        (
            "edq_plain_close",
            r'\"password": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "edq_plain_close_post_budget",
            '{"ok":1} ' * 33 + r'\"password": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "edq_3bs_1bs_close",
            r'\\\"password\": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "edq_stray_prefix",
            r'\"stray \"password": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "dq_escaped_close_str",
            r'"password\": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "dq_escaped_close_num",
            r'"password\": 493826 CARD_EXPIRED',
            "493826",
            "CARD_EXPIRED",
        ),
        (
            "esq_plain_close",
            r"\'password': 'S3CR3T' CARD_EXPIRED",
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "esq_escaped_close",
            r"\'password\': \'S3CR3T\' CARD_EXPIRED",
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "edq_sq_close",
            r"\"password': 'S3CR3T' CARD_EXPIRED",
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "dq_sq_close",
            '"password\': "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "sq_dq_close",
            "'password\": 'S3CR3T' CARD_EXPIRED",
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "auth_next_line_edq_mismatched",
            'authentication:\n  \\"password": "S3CR3T"',
            "S3CR3T",
            '\\"password":',
        ),
        (
            "auth_next_line_dq_escaped_close",
            'authentication:\n  "password\\": "S3CR3T"',
            "S3CR3T",
            '"password\\":',
        ),
        (
            "auth_next_line_esq_plain_close",
            "authentication:\n  \\'password': 'S3CR3T'",
            "S3CR3T",
            "\\'password':",
        ),
        (
            "dq_escaped_close_json_object",
            r'{"password\": 493826, "error_code": "CARD_EXPIRED"}',
            "493826",
            '"error_code": "CARD_EXPIRED"',
        ),
        (
            "dq_escaped_close_json_object_post_budget",
            '{"ok":1} ' * 33
            + r'{"password\": 493826, "error_code": "CARD_EXPIRED"}',
            "493826",
            '"error_code": "CARD_EXPIRED"',
        ),
        (
            "dq_escaped_close_bare_then_quoted",
            r'"password\": S3CR3T, "error_code": "CARD_EXPIRED"',
            "S3CR3T",
            '"error_code": "CARD_EXPIRED"',
        ),
        (
            "dq_escaped_close_num_then_quoted_err",
            r'"password\": 493826 "CARD_EXPIRED"',
            "493826",
            '"CARD_EXPIRED"',
        ),
        (
            "dq_escaped_close_num_then_quoted_foo",
            r'"password\": 493826 "foo"',
            "493826",
            '"foo"',
        ),
        (
            "dq_sq_close_num_then_quoted_err",
            '"password\': 493826, "error_code": "CARD_EXPIRED"',
            "493826",
            '"error_code": "CARD_EXPIRED"',
        ),
        (
            "edq_esq_close_then_edq_err",
            r"\"password\': \'S3CR3T\', \"error_code\": \"CARD_EXPIRED\"",
            "S3CR3T",
            r"\"error_code\": \"CARD_EXPIRED\"",
        ),
        (
            "edq_3bs_close_str_then_err",
            r"\"password\\\": \"S3CR3T\" CARD_EXPIRED",
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "edq_3bs_close_num_then_edq_err",
            r"\"password\\\": 493826, \"error_code\": \"CARD_EXPIRED\"",
            "493826",
            r"\"error_code\": \"CARD_EXPIRED\"",
        ),
    ):
      with self.subTest(mismatched_quote_key=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    self.assertEqual(scrub_sensitive_text(r"It\'s ok"), r"It\'s ok")
    for valid_json_sample, expected_obj in (
        (
            '{"msg": "he said \\"password\\": \\"S3CR3T\\""}',
            {"msg": 'he said "password": "[REDACTED]"'},
        ),
        (
            '{"msg": "\\"password\\": \\"S3CR3T\\""}',
            {"msg": '"password": "[REDACTED]"'},
        ),
        (
            '{"msg": "password\'s value: ok"}',
            {"msg": "password's value: ok"},
        ),
    ):
      with self.subTest(valid_json_preserved=valid_json_sample):
        out = scrub_sensitive_text(valid_json_sample)
        self.assertNotIn("S3CR3T", out)
        self.assertEqual(json.loads(out), expected_obj)
        pb_out = scrub_sensitive_text(budget_prefix + valid_json_sample)
        self.assertNotIn("S3CR3T", pb_out)
        self.assertEqual(json.loads(pb_out[len(budget_prefix) :]), expected_obj)

    # 3. Slash and colon path headers, URL spans, cookies, and token prefixes.
    for sample, expected in (
        (
            "authentication:\n  request/password: samplevalue",
            "authentication:\n  request/password: [REDACTED]",
        ),
        (
            "authentication:\n  request:password: samplevalue",
            "authentication:\n  request:password: [REDACTED]",
        ),
        (
            "authentication:\n  auth:password: samplevalue",
            "authentication:\n  auth:password: [REDACTED]",
        ),
        (
            "authentication:\n  request:password=samplevalue",
            "authentication:\n  request:password=[REDACTED]",
        ),
        (
            "authentication:\n  projects/p/secrets/password: samplevalue",
            "authentication:\n  projects/p/secrets/password: [REDACTED]",
        ),
        (
            "authentication:\n  /request/password: samplevalue",
            "authentication:\n  /request/password: [REDACTED]",
        ),
        (
            "authentication:\n  request/api key: samplevalue",
            "authentication:\n  request/api key: [REDACTED]",
        ),
        (
            "authentication:\n  request:api key: samplevalue",
            "authentication:\n  request:api key: [REDACTED]",
        ),
        (
            "authentication:\n  bearer token: samplevalue",
            "authentication:\n  bearer token: [REDACTED]",
        ),
        (
            "authentication:\n  request/bearer token: samplevalue",
            "authentication:\n  request/bearer token: [REDACTED]",
        ),
        (
            "request/secret/val: samplevalue",
            "request/secret/val: [REDACTED]",
        ),
        (
            "request:auth:password: samplevalue",
            "request:auth:password: [REDACTED]",
        ),
        (
            "auth:credentials:token: samplevalue",
            "auth:credentials:token: [REDACTED]",
        ),
        (
            "password:password: login failed",
            "password:[REDACTED] login failed",
        ),
        (
            "password:secret: FAILED",
            "password:[REDACTED] FAILED",
        ),
        (
            "token:token: expired",
            "token:[REDACTED] expired",
        ),
        (
            "api_key:apikey: rejected",
            "api_key:[REDACTED] rejected",
        ),
        (
            "user:password:password: FAILED",
            "user:password:[REDACTED] FAILED",
        ),
        (
            "password:letmein:password: FAILED",
            "password:[REDACTED] FAILED",
        ),
        (
            "password:hunter:my_token: FAILED",
            "password:[REDACTED] FAILED",
        ),
        (
            "token:abc:def:api_key: x1",
            "token:[REDACTED] x1",
        ),
        (
            "secret:secret: FAILED",
            "secret:[REDACTED] FAILED",
        ),
        (
            "auth:password = hunter2",
            "auth:password = [REDACTED]",
        ),
        (
            "authentication:\n  auth:password = samplevalue",
            "authentication:\n  auth:password = [REDACTED]",
        ),
        (
            "oauth:accessToken: S3CR3T_TOKEN",
            "oauth:accessToken: [REDACTED]",
        ),
        (
            "authentication:\n  auth:apiKey: samplevalue",
            "authentication:\n  auth:apiKey: [REDACTED]",
        ),
        (
            "Auth:Key: samplevalue",
            "Auth:Key: [REDACTED]",
        ),
        (
            "Secret:Access_Key: samplevalue",
            "Secret:Access_Key: [REDACTED]",
        ),
        (
            "secrets:db_password: hunter2",
            "secrets:db_password: [REDACTED]",
        ),
        (
            "authentication:\n  auth:db_password: samplevalue",
            "authentication:\n  auth:db_password: [REDACTED]",
        ),
        (
            "auth:v1:password: S3CR3T",
            "auth:v1:password: [REDACTED]",
        ),
        (
            "auth:oauth2:access_token: S3CR3T",
            "auth:oauth2:access_token: [REDACTED]",
        ),
        (
            "secrets:v2:db_password: hunter2",
            "secrets:v2:db_password: [REDACTED]",
        ),
        (
            "SECRETS:PROD:DB_PASSWORD: hunter2",
            "SECRETS:PROD:DB_PASSWORD: [REDACTED]",
        ),
        (
            "https://oauth2:abc&def99@gitlab.com",
            "https://oauth2:[REDACTED]@gitlab.com",
        ),
        (
            "https://token:p4*ss99@api.example.com",
            "https://token:[REDACTED]@api.example.com",
        ),
        (
            "https://user:a,b@host.example.com",
            "https://user:[REDACTED]@host.example.com",
        ),
        (
            "https://user:a;b@host.example.com",
            "https://user:[REDACTED]@host.example.com",
        ),
        (
            "https://user:a)b@host.example.com",
            "https://user:[REDACTED]@host.example.com",
        ),
        (
            "https://user:a'b@host.example.com",
            "https://user:[REDACTED]@host.example.com",
        ),
        (
            "https://auth.example.com:8443,alice@example.com",
            "https://auth.example.com:8443,alice@example.com",
        ),
        (
            "url=https://example.com:8443,error_code=CARD_EXPIRED,email=alice@corp.com",
            "url=https://example.com:8443,error_code=CARD_EXPIRED,email=alice@corp.com",
        ),
        (
            "https://user:pass@host.example.com:8443,error_code=CARD_EXPIRED,email=alice@corp.com",
            "https://user:[REDACTED]@host.example.com:8443,error_code=CARD_EXPIRED,email=alice@corp.com",
        ),
        (
            "https://example.com/.password=SECRET",
            "https://example.com/.password=[REDACTED]",
        ),
        (
            "https://example.com/-token=SECRET",
            "https://example.com/-token=[REDACTED]",
        ),
        (
            "https://h/q=1/v1/auth/verify: CARD_EXPIRED",
            "https://h/q=1/v1/auth/verify: CARD_EXPIRED",
        ),
        (
            "./password: S3CR3T",
            "./password: [REDACTED]",
        ),
        (
            "../password: S3CR3T",
            "../password: [REDACTED]",
        ),
        (
            "/.password: S3CR3T",
            "/.password: [REDACTED]",
        ),
        (
            "/-password=S3CR3T",
            "/-password=[REDACTED]",
        ),
        (
            "authentication:\n  ./request/password: samplevalue",
            "authentication:\n  ./request/password: [REDACTED]",
        ),
        (
            "https://example.com/.-password=S3CR3T",
            "https://example.com/.-password=[REDACTED]",
        ),
        (
            ".api key: S3CR3T",
            ".api key: [REDACTED]",
        ),
        (
            "./request/api key: S3CR3T",
            "./request/api key: [REDACTED]",
        ),
        (
            "authentication:\n  ./request/api key: samplevalue",
            "authentication:\n  ./request/api key: [REDACTED]",
        ),
        (
            "auth/request:password: samplevalue",
            "auth/request:password: [REDACTED]",
        ),
        (
            "secrets/v1:password: samplevalue",
            "secrets/v1:password: [REDACTED]",
        ),
        (
            "authentication:\n  auth/v1:password: samplevalue",
            "authentication:\n  auth/v1:password: [REDACTED]",
        ),
        (
            "password/v1:secret: FAILED",
            "password/v1:[REDACTED] FAILED",
        ),
        (
            "auth:v1/password: samplevalue",
            "auth:v1/password: [REDACTED]",
        ),
        (
            "authentication:\n  auth:v1/password: samplevalue",
            "authentication:\n  auth:v1/password: [REDACTED]",
        ),
        (
            "auth:request/apikey: samplevalue",
            "auth:request/apikey: [REDACTED]",
        ),
        (
            "auth:oauth2_token: samplevalue",
            "auth:oauth2_token: [REDACTED]",
        ),
        (
            "credentials:ssh_passphrase: samplevalue",
            "credentials:ssh_passphrase: [REDACTED]",
        ),
        (
            "secrets:jwt_signing_key: samplevalue",
            "secrets:jwt_signing_key: [REDACTED]",
        ),
        (
            "auth:Password1: FAILED",
            "auth:[REDACTED] FAILED",
        ),
        (
            "auth:secret42: FAILED",
            "auth:[REDACTED] FAILED",
        ),
        (
            "request:password:samplevalue",
            "request:password:[REDACTED]",
        ),
        (
            "a:" * 20 + "password: samplevalue",
            "a:" * 20 + "password: [REDACTED]",
        ),
        (
            "password:hunter2: FAILED",
            "password:[REDACTED] FAILED",
        ),
        (
            "password:hunter2:",
            "password:[REDACTED]",
        ),
        (
            "password:cGFzc3dvcmQxMjM= CARD_EXPIRED",
            "password:[REDACTED] CARD_EXPIRED",
        ),
        (
            "client_secret:Zm9vYmFy=",
            "client_secret:[REDACTED]",
        ),
        (
            "user:password:hunter2: FAILED",
            "user:password:[REDACTED] FAILED",
        ),
        (
            "config:api_key:sk_live_x9: rejected",
            "config:api_key:[REDACTED] rejected",
        ),
        (
            '{"msg": "password:hunter2: retry"}',
            '{"msg":"password:[REDACTED] retry"}',
        ),
        (
            "authentication:\n  password:hunter2: FAILED",
            "authentication:\n  password:[REDACTED] FAILED",
        ),
        (
            "Cookie:_ga=GA1.2.3; JSESSIONID=9f8e7d6c5b4a",
            "Cookie:[REDACTED]",
        ),
        (
            "api_key:proj1:secret999",
            "api_key:[REDACTED]",
        ),
        (
            "auth:error_code: CARD_EXPIRED",
            "auth:error_code: CARD_EXPIRED",
        ),
        (
            "password:author:hunter2",
            "password:[REDACTED]",
        ),
        (
            "secret:status_code:abc123",
            "secret:[REDACTED]",
        ),
        (
            "token:key_file=abc123",
            "token:[REDACTED]",
        ),
        (
            "password:Password1: FAILED",
            "password:[REDACTED] FAILED",
        ),
        (
            "password:password123:",
            "password:[REDACTED]",
        ),
        (
            "password:Secret42: login failed",
            "password:[REDACTED] login failed",
        ),
        (
            "token:Auth2024: expired",
            "token:[REDACTED] expired",
        ),
        (
            "user:password:Password1: FAILED",
            "user:password:[REDACTED] FAILED",
        ),
        (
            "api_key:apikey7: rejected",
            "api_key:[REDACTED] rejected",
        ),
        (
            'password:my_secret:"x"',
            'password:[REDACTED]"x"',
        ),
        (
            "authentication:\n  auth:key: samplevalue",
            "authentication:\n  auth:key: [REDACTED]",
        ),
        (
            "authentication:\n  secret:access_key: samplevalue",
            "authentication:\n  secret:access_key: [REDACTED]",
        ),
        (
            "aws:secret:access_key: samplevalue",
            "aws:secret:access_key: [REDACTED]",
        ),
        (
            "auth:code: samplevalue",
            "auth:code: [REDACTED]",
        ),
        (
            "auth:header: samplevalue",
            "auth:header: [REDACTED]",
        ),
        (
            "auth:response_uri: https://cb?code=1",
            "auth:response_uri: [REDACTED]",
        ),
        (
            "auth:user:password: S3CR3T",
            "auth:user:password: [REDACTED]",
        ),
        (
            "credentials:aws:secret_access_key: wJalrXUtnFEMI",
            "credentials:aws:secret_access_key: [REDACTED]",
        ),
        (
            "secrets:prod:db_password: hunter2",
            "secrets:prod:db_password: [REDACTED]",
        ),
        (
            "authentication:\n  https://example.com/secret_token",
            "authentication:\n  [REDACTED]",
        ),
        (
            "authentication:\n  https://user:pass@example.com/api",
            "authentication:\n  [REDACTED]",
        ),
        (
            "database_url:\n  postgres://u:p@host",
            "database_url:\n  [REDACTED]",
        ),
        (
            "error at https://api.example.com/v1/auth/verify: CARD_EXPIRED",
            "error at https://api.example.com/v1/auth/verify: CARD_EXPIRED",
        ),
        (
            "https://auth.example.com:8443/healthz",
            "https://auth.example.com:8443/healthz",
        ),
        (
            "https://example.com/cb?access_token=SECRET&error_code=CARD_EXPIRED",
            "https://example.com/cb?access_token=[REDACTED]&error_code=CARD_EXPIRED",
        ),
        (
            "https://oauth2:glpat-AbCdEf123456@gitlab.com/g/r.git",
            "https://oauth2:[REDACTED]@gitlab.com/g/r.git",
        ),
        (
            "https://x-access-token:0123456789abcdef@github.com/o/r.git",
            "https://x-access-token:[REDACTED]@github.com/o/r.git",
        ),
        (
            "https://password:SECRET_PW@example.com:8443/healthz",
            "https://password:[REDACTED]@example.com:8443/healthz",
        ),
        (
            "https://alice:hunter2@example.com/repo",
            "https://alice:[REDACTED]@example.com/repo",
        ),
        (
            "wss://token:ws_secret_999@ws.example.com/stream",
            "wss://token:[REDACTED]@ws.example.com/stream",
        ),
        (
            "ftp://password:ftp_secret_999@ftp.example.com/pub",
            "ftp://password:[REDACTED]@ftp.example.com/pub",
        ),
        (
            r"https:\/\/oauth2:glpat-AbCdEf123456@gitlab.com\/g\/r.git",
            r"https:\/\/oauth2:[REDACTED]@gitlab.com\/g\/r.git",
        ),
        (
            "uri:/login/password=hunter2",
            "uri:/login/password=[REDACTED]",
        ),
        (
            "x:/a/b/c/api_key=SECRET999",
            "x:/a/b/c/api_key=[REDACTED]",
        ),
        (
            "path:/request/password: samplevalue",
            "path:/request/password: [REDACTED]",
        ),
        (
            "see https://example.com/v1/password: S3CR3T_VAL next",
            "see https://example.com/v1/password: [REDACTED] next",
        ),
        (
            "see https://example.com/v1/api_key: sk_test_mysecret_12345678",
            "see https://example.com/v1/api_key: [REDACTED]",
        ),
        (
            "password=p&ss=w0rd",
            "password=[REDACTED]",
        ),
        (
            "token=abc123&sig=def456",
            "token=[REDACTED]",
        ),
        (
            "X-Goog-Credential=abc&X-Goog-Signature=deadbeef",
            "X-Goog-Credential=[REDACTED]",
        ),
        (
            "access_token=TOK1&client_secret=SEC2",
            "access_token=[REDACTED]&client_secret=[REDACTED]",
        ),
        (
            "request/error_code: CARD_EXPIRED",
            "request/error_code: CARD_EXPIRED",
        ),
        (
            "usage.prompt token: 812",
            "usage.prompt token: 812",
        ),
        (
            "usage/prompt token: 812",
            "usage/prompt token: 812",
        ),
        (
            "request/prompt token: 42",
            "request/prompt token: 42",
        ),
        (
            "password/prompt token: SECRET",
            "password/prompt token: [REDACTED]",
        ),
    ):
      with self.subTest(path_header=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    for label, sample, secret_val, must_keep in (
        (
            "balanced_dq_esc_close_then_secrets",
            'note="password\\": 123456" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\\": [REDACTED]"',
        ),
        (
            "balanced_dq_sq_close_then_secrets",
            'note="password\': 123456" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\': [REDACTED]"',
        ),
        (
            "balanced_dq_esc_close_then_ctor",
            'note="password\\": 123456" secret=SecretStr("TOPSECRET")',
            "TOPSECRET",
            'note="password\\": [REDACTED]"',
        ),
        (
            "post_budget_array_mismatched_then_unicode_pw",
            budget_prefix
            + '["password\\": 123456", "authentication:\\u000apassword: TOPSECRET"]',
            "TOPSECRET",
            "",
        ),
        (
            "balanced_edq_3bs_close_then_secrets",
            r'note=\"password\\\": 123456\" secrets=["TOPSECRET"]',
            "TOPSECRET",
            r"note=\"password\\\": [REDACTED]\"",
        ),
        (
            "balanced_edq_sq_close_then_secrets",
            r"note=\"password" + "': 123456" + r'\" secrets=["TOPSECRET"]',
            "TOPSECRET",
            r"note=\"password" + "': [REDACTED]" + r"\"",
        ),
        (
            "balanced_dq_inner_tail_bar",
            'note="password\\": 123456 bar" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\\": [REDACTED] bar"',
        ),
        (
            "balanced_dq_inner_tail_comma",
            'note="password\\": 123456, other=1" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\\": [REDACTED], other=1"',
        ),
        (
            "balanced_dq_sq_inner_tail_ok",
            'note="password\': 123456 ok" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\': [REDACTED] ok"',
        ),
        (
            "balanced_dq_escaped_val_tail_bar",
            'note="password\\": \\"123456\\" bar" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\\": \\"[REDACTED]\\" bar"',
        ),
        (
            "balanced_dq_inner_tail_token_and_outer_secrets",
            'note="password\\": 123456; token=INNER_SEC" secrets=["TOPSECRET"]',
            "INNER_SEC",
            'note="password\\": [REDACTED]; token=[REDACTED]"',
        ),
        (
            "balanced_edq_3bs_inner_tail_bar",
            r"note=\"password\\\": 123456 bar\" secrets=[\"TOPSECRET\"]",
            "TOPSECRET",
            r"note=\"password\\\": [REDACTED] bar\"",
        ),
        (
            "balanced_dq_inner_tail_digits",
            'note="password\\": 123456 789" secrets=["TOPSECRET"]',
            "TOPSECRET",
            'note="password\\": [REDACTED] 789"',
        ),
        (
            "balanced_dq_unclosed_inner_sq_preserves_error_code",
            'note="password\': \'123456" error_code="CARD_EXPIRED"',
            "123456",
            'error_code="CARD_EXPIRED"',
        ),
        (
            "balanced_edq_unclosed_inner_sq_preserves_error_code",
            r"note=\"password': '123456\" error_code=\"CARD_EXPIRED\"",
            "123456",
            r"error_code=\"CARD_EXPIRED\"",
        ),
        (
            "url_oauth_query_client_secret",
            "GET https://auth.example.com/oauth/token?"
            "grant_type=authorization_code&redirect_uri="
            "https://app.example.com/cb&client_secret=abc999zz&code=xyz",
            "abc999zz",
            "https://auth.example.com/oauth/token?",
        ),
        (
            "url_post_body_client_secret",
            "POST body: grant_type=authorization_code&code=xyz&redirect_uri="
            "https://app.example.com/cb&client_id=app1&client_secret=abc999zz",
            "abc999zz",
            "redirect_uri=https://app.example.com/cb",
        ),
        (
            "url_json_amp_access_token",
            '{"url": "https://api.example.com/v1/data&access_token=abc999zz"}',
            "abc999zz",
            "https://api.example.com/v1/data",
        ),
        (
            "url_amp_password",
            "next=https://app.example.com/home&password=hunter2zz",
            "hunter2zz",
            "next=https://app.example.com/home",
        ),
        (
            "url_pipe_token",
            "GET|https://api.example.com/v1|token=abc123zz|200",
            "abc123zz",
            "GET|https://api.example.com/v1|",
        ),
        (
            "url_html_gt_token",
            "<a href=https://h.example.com/x>token=abc123zz</a>",
            "abc123zz",
            "<a href=https://h.example.com/x>",
        ),
        (
            "url_star_password",
            "https://h.example.com/x*password=abc999",
            "abc999",
            "https://h.example.com/x*",
        ),
        (
            "url_path_eq_token",
            "https://h.example.com/dl/token=abc123zz/file.zip",
            "abc123zz",
            "https://h.example.com/dl/",
        ),
        (
            "url_path_colon_password",
            "https://h.example.com/a/password:hunter2/b",
            "hunter2",
            "https://h.example.com/a/password:",
        ),
        (
            "url_path_auth_colon_pw_eq",
            "see https://example.com/foo/auth:password=SEC1 ok",
            "SEC1",
            " ok",
        ),
        (
            "balanced_edq_unclosed_inner_esq_preserves_error_code",
            r"note=\"password\': \'123456\" error_code=\"CARD_EXPIRED\"",
            "123456",
            r"error_code=\"CARD_EXPIRED\"",
        ),
        (
            "pathless_url_amp_client_secret_then_email",
            "redirect_uri=https://app.example.com&client_secret=abc999zz&login_hint=alice@example.com",
            "abc999zz",
            "redirect_uri=https://app.example.com",
        ),
        (
            "pathless_url_amp_password_then_email",
            "next=https://app.example.com&password=hunter2zz&email=a@b.co",
            "hunter2zz",
            "next=https://app.example.com",
        ),
        (
            "pathless_url_comma_password_then_email",
            "url=https://h.example.com,password=abc999,user=a@b.c",
            "abc999",
            "user=a@b.c",
        ),
        (
            "pathless_url_semi_token_then_email",
            "https://h.example.com;token=abc999;u=a@b",
            "abc999",
            "u=a@b",
        ),
        (
            "pathless_url_amp_secret_colon_time_then_email",
            "https://example.com&client_secret=abc999&t=12:30&login_hint=a@b.c",
            "abc999",
            "https://example.com",
        ),
        (
            "pathless_url_comma_password_corp_email",
            "url=https://example.com,password=S3CR3T,email=alice@corp.com",
            "S3CR3T",
            "email=alice@corp.com",
        ),
        (
            "pathless_url_semi_api_key_corp_email",
            "url=https://example.com;api_key=S3CR3T;actor=alice@corp.com",
            "S3CR3T",
            "actor=alice@corp.com",
        ),
        (
            "pathless_url_paren_comma_secret_corp_email",
            "(https://example.com),secret=S3CR3T,contact=alice@corp.com",
            "S3CR3T",
            "contact=alice@corp.com",
        ),
        (
            "pathless_url_json_amp_access_token_then_email",
            '{"url": "https://api.example.com&access_token=abc999zz&user=alice@corp.com"}',
            "abc999zz",
            "https://api.example.com",
        ),
        (
            "pathless_url_escaped_sq_comma_password_then_email",
            r"url=https://example.com\',password=S3CR3T,email=alice@corp.com",
            "S3CR3T",
            "email=alice@corp.com",
        ),
    ):
      with self.subTest(round19_guard=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    both_inner_and_outer = scrub_sensitive_text(
        'note="password\\": 123456; token=INNER_SEC" secrets=["TOPSECRET"]'
    )
    self.assertNotIn("123456", both_inner_and_outer)
    self.assertNotIn("INNER_SEC", both_inner_and_outer)
    self.assertNotIn("TOPSECRET", both_inner_and_outer)

    pb_unclosed_sq_json = scrub_sensitive_text(
        budget_prefix
        + '{"note": "password\': \'123456", "error_code": "CARD_EXPIRED"}'
    )
    self.assertNotIn("123456", pb_unclosed_sq_json)
    self.assertEqual(
        json.loads(pb_unclosed_sq_json[len(budget_prefix) :]),
        {"note": "password': [REDACTED]", "error_code": "CARD_EXPIRED"},
    )

    # 4. Linear-time ASCII unicode unescaping & colon-chain perf + parity.
    for raw_seq, expected in (
        (r"\u0070", "p"),
        (r"\\u0070", r"\\u0070"),
        (r"\\\u0070", r"\\p"),
        (r"\u0020", " "),
        (r"\u007e", "~"),
        (r"\u0022", r"\u0022"),
        (r"\u005c", r"\u005c"),
        (r"\u005C", r"\u005C"),
        (r"\u007f", r"\u007f"),
        (r"\u007F", r"\u007F"),
        (r"\u001f", r"\u001f"),
    ):
      with self.subTest(ascii_unicode_parity=raw_seq):
        self.assertEqual(
            _unescape_safe_ascii_unicode_escapes(raw_seq), expected
        )

    for label, payload, expected_suffix in (
        ("bs40k_x_u0070", "\\" * 40000 + "x \\u0070", "x p"),
        ("bs40k_u0070", "\\" * 40000 + "\\u0070", "\\\\p"),
    ):
      with self.subTest(linear_backslash_perf=label):
        unescaped, dt_unescape = _timed_scrub_median_sec(
            _unescape_safe_ascii_unicode_escapes, payload
        )
        self.assertTrue(unescaped.endswith(expected_suffix))
        self.assertLess(
            dt_unescape, 5.0, f"{label} unescape took {dt_unescape:.3f}s"
        )

        scrubbed, dt_scrub = _timed_scrub_median_sec(
            scrub_sensitive_text, payload
        )
        self.assertEqual(scrubbed, payload)
        self.assertLess(dt_scrub, 5.0, f"{label} scrub took {dt_scrub:.3f}s")

    colons_payload = "a:" * 20000
    colons_out, dt_colons = _timed_scrub_median_sec(
        scrub_sensitive_text, colons_payload
    )
    self.assertEqual(colons_out, colons_payload)
    self.assertLess(dt_colons, 5.0, f"colons_payload took {dt_colons:.3f}s")

    for label, payload in (
        ("url_auth_colon_comma_50k", "https://u" + ":1," * 50000),
        ("url_auth_paren_50k", "https://u:" + ")" * 50000),
        ("url_auth_alnum_comma_50k", "https://u:1" + "a," * 50000),
        ("leading_path_punct_50k", "./-" * 50000),
        ("unclosed_dq_50k", '"' + "a" * 50000),
        ("many_dq_50k", '"' * 50000),
    ):
      with self.subTest(linear_url_or_punct_perf=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertEqual(out, payload)
        self.assertLess(elapsed, 5.0, f"{label} took {elapsed:.3f}s")

    for label, payload_fn, expected_fn in (
        (
            "repeated_auth_slash",
            lambda n: "auth/" * n + "tenant:field",
            lambda n: "auth/" * n + "tenant:[REDACTED]",
        ),
        (
            "repeated_auth_v1_colon",
            lambda n: "auth:v1:" * n + "field",
            lambda n: "auth:[REDACTED]",
        ),
        (
            "repeated_auth_plus_v1_colon",
            lambda n: "auth:" + "v1:" * n + "field",
            lambda n: "auth:[REDACTED]",
        ),
        (
            "repeated_auth_space_colon",
            lambda n: "auth: " * n + "field",
            lambda n: "auth: [REDACTED] " * (n // 2) + "field"
            if n % 2 == 0
            else "auth: [REDACTED]",
        ),
        (
            "repeated_auth_oauth2_space_colon",
            lambda n: "auth: oauth2: " * n + "field",
            lambda n: "auth: [REDACTED] " * (n - 1)
            + "auth: oauth2: [REDACTED]",
        ),
        (
            "repeated_auth_v1_v2_space_colon",
            lambda n: "auth: v1: v2: " * n + "field",
            lambda n: (
                "auth: [REDACTED] v2: " * (n - 4)
                + "auth: v1: v2: " * 4
                + "[REDACTED]"
            ),
        ),
        (
            "url_userinfo_many_amps",
            lambda n: "https://token:S" + "&k=v" * n + "@example.test/repo",
            lambda n: "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "url_multi_at_many_amps",
            lambda n: "https://user:a@b" + "&k=v" * n + "@example.test/repo",
            lambda n: "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "repeated_auth_tight_double_colon",
            lambda n: "auth:auth:" * n + "field",
            lambda n: "auth:[REDACTED]",
        ),
        (
            "repeated_auth_space_double_colon",
            lambda n: "auth: auth: " * n + "field",
            lambda n: "auth: [REDACTED] " * n + "field",
        ),
        (
            "repeated_auth_oauth2_creds_nl",
            lambda n: "auth: oauth2: credentials:\n" * n + "password: S3CR3T",
            lambda n: (
                "auth: oauth2: credentials:\n" * n + "password: [REDACTED]"
            ),
        ),
        (
            "repeated_auth_nl_env",
            lambda n: "auth:\nenv: " * n + "field",
            lambda n: (
                "auth:\n[REDACTED] " * (n - 1) + "auth:\nenv: [REDACTED]"
            ),
        ),
        (
            "repeated_auth_v1_nl",
            lambda n: "auth: v1:\n" * n + "field",
            lambda n: "auth: v1:\n" * n + "[REDACTED]",
        ),
        (
            "repeated_auth_auth_v1_sp",
            lambda n: "auth: auth/v1: " * n + "field",
            lambda n: "auth: [REDACTED] " * n + "field",
        ),
        (
            "repeated_auth_v1_auth_tight",
            lambda n: "auth/v1:auth:" * n + "field",
            lambda n: "auth/v1:[REDACTED]",
        ),
        (
            "repeated_auth_oauth2_auth_sp",
            lambda n: "auth: oauth2: auth: " * n + "field",
            lambda n: (
                "auth: [REDACTED] auth: [REDACTED] oauth2: [REDACTED] "
                * (n // 2 - 1)
                + "auth: [REDACTED] auth: [REDACTED] oauth2: auth: [REDACTED]"
            ),
        ),
        (
            "repeated_auth_nl_env_nl",
            lambda n: "auth:\nenv:\n" * n + "field",
            lambda n: "auth:\nenv:\n" * n + "[REDACTED]",
        ),
        (
            "repeated_user_auth_v1_pw",
            lambda n: 'user_auth/v1:password="S" ' * n,
            lambda n: 'user_auth/v1:password="[REDACTED]" ' * n,
        ),
        (
            "repeated_secret_store_v1_pw",
            lambda n: 'secret_store:v1:password="S" ' * n,
            lambda n: 'secret_store:v1:password="[REDACTED]" ' * n,
        ),
        (
            "repeated_auth_creds_mm_quote",
            lambda n: 'auth: credentials:\n  "password\': "S"\n' * (n // 4),
            lambda n: (
                'auth: credentials:\n  "password\': "[REDACTED]"\n' * (n // 4)
            ),
        ),
        (
            "repeated_auth_v1_nl_b64_eq",
            lambda n: "auth: v1:\nc2VjcmV0=\n" * (n // 4),
            lambda n: "auth: v1:\n[REDACTED]\n" * (n // 4),
        ),
        (
            "repeated_auth_oauth2_4l_key",
            lambda n: (
                'auth: oauth2:\n  v1:\n    v2:\n      key="S"\n' * (n // 4)
            ),
            lambda n: (
                'auth: oauth2:\n  v1:\n    v2:\n      key="[REDACTED]"\n'
                * (n // 4)
            ),
        ),
        (
            "mismatched_long_upper_run_key",
            lambda n: (
                'authentication:\n  "aa-'
                + ("A" * n)
                + 'apassword--1\': "S3CR3T"'
            ),
            lambda n: (
                'authentication:\n  "aa-'
                + ("A" * n)
                + 'apassword--1\': "[REDACTED]"'
            ),
        ),
    ):
      with self.subTest(linear_scaling_4k_vs_16k=label):
        small_payload = payload_fn(4000)
        large_payload = payload_fn(16000)
        scrub_sensitive_text(small_payload)
        small_times: list[float] = []
        large_times: list[float] = []
        out_small = ""
        out_large = ""
        for _ in range(5):
          t_small = time.process_time()
          out_small = scrub_sensitive_text(small_payload)
          small_times.append(time.process_time() - t_small)
          t_large = time.process_time()
          out_large = scrub_sensitive_text(large_payload)
          large_times.append(time.process_time() - t_large)
        dt_small = sorted(small_times)[2]
        dt_large = sorted(large_times)[2]
        self.assertEqual(out_small, expected_fn(4000))
        self.assertEqual(out_large, expected_fn(16000))
        self.assertLess(dt_large, 5.0)
        self.assertLess(dt_large / max(dt_small, 1e-4), 8.0)

    # 5. Review 4 regressions (even-backslash JSON keys, prose comma, long
    #    mismatched keys, JSON string header lookalikes, tight container =,
    #    userinfo &name=, linear container head, HTTP method + path).
    for label, sample, secret_val, must_keep in (
        (
            "even_2bs_open_quote_nl_nl",
            r'{\\"password":' + "\n\n" + 'S3CR3T,"error_code":"CARD_EXPIRED"}',
            "S3CR3T",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "even_4bs_open_quote_nl_nl",
            r'{\\\\"password":'
            + "\n\n"
            + 'S3CR3T,"error_code":"CARD_EXPIRED"}',
            "S3CR3T",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "even_2bs_open_quote_escaped_nl_nl",
            r'{\\"password":\n\nS3CR3T,"error_code":"CARD_EXPIRED"}',
            "S3CR3T",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "even_2bs_open_quote_post_budget",
            budget_prefix
            + r'{\\"password":'
            + "\n\n"
            + 'S3CR3T,"error_code":"CARD_EXPIRED"}',
            "S3CR3T",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "json_comma_after_digit_nl_nl",
            budget_prefix + '{"a": 1, "password":\n\n S3CR3T}',
            "S3CR3T",
            '"a": 1',
        ),
        (
            "json_comma_after_string_nl_nl",
            budget_prefix + '{"a": "x", "password":\n\n S3CR3T}',
            "S3CR3T",
            '"a": "x"',
        ),
        (
            "json_comma_after_bool_nl_nl",
            budget_prefix + '{"a": true, "password":\n\n S3CR3T}',
            "S3CR3T",
            '"a": true',
        ),
        (
            "long_1025_mismatched_edq_key",
            r"\"" + "a" * 1016 + '.password": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "long_1025_mismatched_edq_key_post_budget",
            budget_prefix
            + r"\""
            + "a" * 1016
            + '.password": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "long_1025_mismatched_dq_esc_close",
            '"' + "a" * 1016 + r'.password\": "S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "leading_ws_mismatched_edq_sq_key",
            r"\" password\': " + '"S3CR3T" CARD_EXPIRED',
            "S3CR3T",
            "CARD_EXPIRED",
        ),
        (
            "post_budget_json_header_lookalike_str",
            budget_prefix + '{"password":\n"SampleMarker_password\': one",'
            '"error_code":"CARD_EXPIRED"}',
            "SampleMarker_password",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "oversized_17k_json_header_lookalike_str",
            '{"pad":"'
            + "a" * 17000
            + '","password":\n"SampleMarker_password\': one",'
            '"error_code":"CARD_EXPIRED"}',
            "SampleMarker_password",
            '"error_code":"CARD_EXPIRED"',
        ),
        (
            "bare_key_nl_header_lookalike_str",
            'password:\n"SampleMarker_password\': one"',
            "SampleMarker_password",
            'password:\n"[REDACTED]"',
        ),
        (
            "bare_key_nl_escaped_dq_lookalike_str",
            r"password:" + "\n" + r"\"SampleMarker_password" + "': one\"",
            "SampleMarker_password",
            "[REDACTED]",
        ),
    ):
      with self.subTest(review4_guard=label):
        out = scrub_sensitive_text(sample)
        self.assertNotIn(secret_val, out)
        self.assertIn("[REDACTED]", out)
        if must_keep:
          self.assertIn(must_keep, out)

    for s3_label, s3_payload, s3_secret, s3_keep in (
        (
            "header_lookalike",
            budget_prefix + '{"password":\n"SampleMarker_password\': one",'
            '"error_code":"CARD_EXPIRED"}',
            "SampleMarker_password",
            "CARD_EXPIRED",
        ),
        (
            "json_nextline_bare_kv",
            budget_prefix + '{"password":\ntoken: S3CR3T}',
            "S3CR3T",
            "token",
        ),
    ):
      with self.subTest(review4_s3=s3_label):
        s3_out = extract_s3_outcome_first(
            {
                "turns": [
                    {
                        "turn_index": 0,
                        "turn_id": f"inv_{s3_label}",
                        "events": [
                            {
                                "author": "customer_ops_agent",
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": s3_payload}],
                                },
                            }
                        ],
                    }
                ]
            },
            metrics={"error_summary": s3_payload},
        )
        self.assertNotIn(s3_secret, s3_out)
        self.assertIn(s3_keep, s3_out)
        self.assertIn("[REDACTED]", s3_out)

    for sample, expected in (
        (
            'Field, "password":\n\nERROR: CARD_EXPIRED',
            'Field, "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            'I typed, "password":\n\nERROR: CARD_EXPIRED',
            'I typed, "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            '{"msg": "Field, \\"password\\":\\n\\nERROR: CARD_EXPIRED"}',
            '{"msg": "Field, \\"password\\":\\n\\nERROR: CARD_EXPIRED"}',
        ),
        (
            'auth/v1:password="SampleMarker"',
            'auth/v1:password="[REDACTED]"',
        ),
        (
            'authentication:\n  auth/v1:password="SampleMarker"',
            'authentication:\n  auth/v1:password="[REDACTED]"',
        ),
        (
            'auth:password="SampleMarker"',
            'auth:password="[REDACTED]"',
        ),
        (
            'auth:v1:password="SampleMarker"',
            'auth:v1:password="[REDACTED]"',
        ),
        (
            "auth/v1:password=SampleMarker",
            "auth/v1:password=[REDACTED]",
        ),
        (
            'auth/v1:password={"k":"v"}',
            "auth/v1:password=[REDACTED]",
        ),
        (
            "secret:Zm9vYmFy= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth:password=, CARD_EXPIRED",
            "auth:[REDACTED], CARD_EXPIRED",
        ),
        (
            "auth:password=\n\nCARD_EXPIRED",
            "auth:[REDACTED]\n\nCARD_EXPIRED",
        ),
        (
            '{"password":\ntoken: S3CR3T}',
            '{"password":\ntoken: [REDACTED]}',
        ),
        (
            budget_prefix + '{"password":\ntoken: S3CR3T}',
            budget_prefix + '{"password":\ntoken: [REDACTED]}',
        ),
        (
            '{"password":\n"token": "S3CR3T"}',
            '{"password":\n"token": "[REDACTED]"}',
        ),
        (
            'password:\n"SampleMarker_password\': one:"',
            'password:\n"[REDACTED]"',
        ),
        (
            'password:\n"SampleMarker_password\': one="',
            'password:\n"[REDACTED]"',
        ),
        (
            'password:\n"SampleMarker_password\': one is"',
            'password:\n"[REDACTED]"',
        ),
        (
            'password:\n"SampleMarker_password\': "',
            'password:\n"[REDACTED]"',
        ),
        (
            '"password":\n"SampleMarker_password\': "',
            '"password":\n"[REDACTED]"',
        ),
        (
            "password:\n\"SampleMarker_password': one",
            "password:\n\"SampleMarker_password': [REDACTED]",
        ),
        (
            'authentication:\n  "password": "S3CR3T"',
            'authentication:\n  "password": "[REDACTED]"',
        ),
        (
            r"authentication:" + '\n  "password\\": "S3CR3T"',
            r"authentication:" + '\n  "password\\": "[REDACTED]"',
        ),
        (
            "authentication:\n  \"password': S3CR3T",
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            "GET /v1/password/: S3CR3T",
            "GET /v1/password/: [REDACTED]",
        ),
        (
            "GET /oauth/token/: S3CR3T",
            "GET /oauth/token/: [REDACTED]",
        ),
        (
            "GET /v1/auth/verify/: CARD_EXPIRED",
            "GET /v1/auth/verify/: CARD_EXPIRED",
        ),
        (
            "https://token:SampleMarker&error_code=CARD_EXPIRED@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:SampleMarker&author=me@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:SampleMarker&token=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://token:foo,secret=SampleMarker@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://token:foo;secret=SampleMarker@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:1234&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://token:12345&part=v@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://token:12345,part=v@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:8443&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://alice.smith:1234&part=v@example.test/repo",
            "https://alice.smith:[REDACTED]@example.test/repo",
        ),
        (
            "https://example.com:8443,email=alice@example.com",
            "https://example.com:8443,email=alice@example.com",
        ),
        (
            "https://example.com:8443&token=SampleSecret&next=alice@example.com",
            "https://example.com:8443&token=[REDACTED]",
        ),
        (
            "https://example.com:8443&email=user@corp.com/x",
            "https://example.com:8443&email=user@corp.com/x",
        ),
        (
            "https://example.com:8443&token=SampleSecret&next=alice@example.com/callback",
            "https://example.com:8443&token=[REDACTED]",
        ),
        (
            "https://alice.smith:SampleMarker&status=1@example.test",
            "https://alice.smith:[REDACTED]@example.test",
        ),
        (
            "https://alice.smith:SampleMarker&token=v@example.test",
            "https://alice.smith:[REDACTED]@example.test",
        ),
        (
            "https://alice.smith:SampleMarker&author=me@example.test",
            "https://alice.smith:[REDACTED]@example.test",
        ),
        (
            "https://localhost:SampleMarker&token=v@example.test",
            "https://localhost:[REDACTED]@example.test",
        ),
        (
            "https://alice.smith:1234&part=v@example.test",
            "https://alice.smith:[REDACTED]@example.test",
        ),
        (
            "https://alice.smith:9999&token=SECRET123@example.test",
            "https://alice.smith:[REDACTED]@example.test",
        ),
        (
            "https://user:sec@ret&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@ss&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:pass@host.example.com:8443,email=alice@corp.com",
            "https://user:[REDACTED]@host.example.com:8443,email=alice@corp.com",
        ),
        (
            "https://user:pass@host.example.com,email=alice@corp.com",
            "https://user:[REDACTED]@host.example.com,email=alice@corp.com",
        ),
        (
            "https://localhost:8080&token=SampleSecret&email=alice@example.com",
            "https://localhost:8080&token=[REDACTED]",
        ),
        (
            "https://host:nonport&token=SampleSecret",
            "https://host:nonport&token=[REDACTED]",
        ),
        (
            "https://example.com:8443) email=alice@example.com",
            "https://example.com:8443) email=alice@example.com",
        ),
        (
            'auth/v1:password= "SampleMarker"',
            'auth/v1:password= "[REDACTED]"',
        ),
        (
            "auth/v1:password= SampleMarker",
            "auth/v1:password= [REDACTED]",
        ),
        (
            'auth/v1:password= {"k": "SampleMarker"}',
            "auth/v1:password= [REDACTED]",
        ),
        (
            'auth/v1:password= ["SampleMarker"]',
            "auth/v1:password= [REDACTED]",
        ),
        (
            'auth/v1:password=\n"SampleMarker"',
            'auth/v1:password=\n"[REDACTED]"',
        ),
        (
            'authentication:\n  auth/v1:password= "SampleMarker"',
            'authentication:\n  auth/v1:password= "[REDACTED]"',
        ),
        (
            'auth:password= "SampleMarker"',
            'auth:password= "[REDACTED]"',
        ),
        (
            'SECRETS:PROD:DB_PASSWORD= "SampleMarker"',
            'SECRETS:PROD:DB_PASSWORD= "[REDACTED]"',
        ),
        (
            'auth:v1:v2:v3:password="SampleMarker"',
            'auth:v1:v2:v3:password="[REDACTED]"',
        ),
        (
            "auth:v1:v2:v3:password: SampleMarker",
            "auth:v1:v2:v3:password: [REDACTED]",
        ),
        (
            "auth/v1:error_code=CARD_EXPIRED",
            "auth/v1:error_code=CARD_EXPIRED",
        ),
        (
            "auth/v1: error_code=CARD_EXPIRED",
            "auth/v1: error_code=CARD_EXPIRED",
        ),
        (
            'auth/v1: password="SampleMarker"',
            'auth/v1: password="[REDACTED]"',
        ),
        (
            'auth/v1: password: "SampleMarker"',
            'auth/v1: password: "[REDACTED]"',
        ),
        (
            'auth/v1: password={"k": "SampleMarker"}',
            "auth/v1: password=[REDACTED]",
        ),
        (
            'auth: password="SampleMarker"',
            'auth: password="[REDACTED]"',
        ),
        (
            'authentication:\n  auth/v1: password="SampleMarker"',
            'authentication:\n  auth/v1: password="[REDACTED]"',
        ),
        (
            "auth: oauth2:access_token: S3CR3T",
            "auth: oauth2:access_token: [REDACTED]",
        ),
        (
            'auth: v1:password="SampleMarker"',
            'auth: v1:password="[REDACTED]"',
        ),
        (
            '{"credentials.status": "S3CR3T"}',
            '{"credentials.status":"[REDACTED]"}',
        ),
        (
            "auth:status=S3CR3T",
            "auth:status=[REDACTED]",
        ),
        (
            "auth/v1:status=S3CR3T",
            "auth/v1:status=[REDACTED]",
        ),
        (
            "credentials:status=S3CR3T_VAL",
            "credentials:status=[REDACTED]",
        ),
        (
            "credentials:status: S3CR3T_VAL",
            "credentials:status: [REDACTED]",
        ),
        (
            "credentials:status: ok",
            "credentials:status: ok",
        ),
        (
            r"password:" + "\n" + r"\"SampleMarker_password\': \"CARD_EXPIRED",
            r"password:" + "\n" + r"\"[REDACTED]\"CARD_EXPIRED",
        ),
        (
            'password:\n\\"SampleMarker_password\': \\"CARD_EXPIRED',
            'password:\n\\"[REDACTED]\\"CARD_EXPIRED',
        ),
        (
            r"{\"password\":"
            + "\n"
            + r"\"SampleMarker_password\': \"two\",\"error_code\":\"CARD_EXPIRED\"}",
            r"{\"password\":"
            + "\n"
            + r"\"SampleMarker_password\': \"[REDACTED]\",\"error_code\":\"CARD_EXPIRED\"}",
        ),
        (
            'password:\n"SampleMarker_password\': "CARD_EXPIRED',
            'password:\n"[REDACTED]"CARD_EXPIRED',
        ),
        (
            '"password":\n"SampleMarker_password\': "CARD_EXPIRED',
            '"password":\n"[REDACTED]"CARD_EXPIRED',
        ),
        (
            r"{\"password\":"
            + "\n"
            + r'\"SampleMarker_password": one\",\"error_code\":\"CARD_EXPIRED\"}',
            r"{\"password\":"
            + "\n"
            + r'[REDACTED]": one\",\"error_code\":\"CARD_EXPIRED\"}',
        ),
        (
            "auth:\n  \"SampleMarker_password': one\ntail_code: OK",
            "auth:\n  \"SampleMarker_password': [REDACTED]\ntail_code: OK",
        ),
        (
            "secret:\n  \"SampleMarker_password': one",
            "secret:\n  \"SampleMarker_password': [REDACTED]",
        ),
        (
            "authentication:\n  \"SampleMarker_password': one",
            "authentication:\n  \"SampleMarker_password': [REDACTED]",
        ),
        (
            'auth/v1:key="SampleMarker"',
            'auth/v1:key="[REDACTED]"',
        ),
        (
            'auth:v1:key="SampleMarker"',
            'auth:v1:key="[REDACTED]"',
        ),
        (
            'auth/v1: key="SampleMarker"',
            'auth/v1: key="[REDACTED]"',
        ),
        (
            'auth:v1: key="SampleMarker"',
            'auth:v1: key="[REDACTED]"',
        ),
        (
            'auth: v1:key="SampleMarker"',
            'auth: v1:key="[REDACTED]"',
        ),
        (
            'auth/v1:code="SampleMarker"',
            'auth/v1:code="[REDACTED]"',
        ),
        (
            'auth/v1:header="SampleMarker"',
            'auth/v1:header="[REDACTED]"',
        ),
        (
            'authentication:\n  auth/v1:key="SampleMarker"',
            'authentication:\n  auth/v1:key="[REDACTED]"',
        ),
        (
            'SECRETS:PROD: KEY="SampleMarker"',
            'SECRETS:PROD: KEY="[REDACTED]"',
        ),
        (
            'auth/v1:status="SampleMarker"',
            'auth/v1:status="[REDACTED]"',
        ),
        (
            'credentials:status="SampleMarker"',
            'credentials:status="[REDACTED]"',
        ),
        (
            "auth/v1:status=SampleMarker",
            "auth/v1:status=[REDACTED]",
        ),
        (
            'auth/v1:status={"k": "SampleMarker"}',
            "auth/v1:status=[REDACTED]",
        ),
        (
            'secrets:db="SampleMarker"',
            'secrets:db="[REDACTED]"',
        ),
        (
            'auth:status="SampleMarker"',
            'auth:status="[REDACTED]"',
        ),
        (
            r"auth:password=\nbenign_key=CARD_EXPIRED",
            r"auth:[REDACTED]\nbenign_key=CARD_EXPIRED",
        ),
        (
            r"auth:password=\nerror_code=CARD_EXPIRED",
            r"auth:[REDACTED]\nerror_code=CARD_EXPIRED",
        ),
        (
            "auth: v1:error_code=CARD_EXPIRED",
            "auth: v1:error_code=CARD_EXPIRED",
        ),
        (
            "auth/v1: error_code = CARD_EXPIRED",
            "auth/v1: error_code = CARD_EXPIRED",
        ),
        (
            "auth/v1:error_code = CARD_EXPIRED",
            "auth/v1:error_code = CARD_EXPIRED",
        ),
        (
            "https://user:p@ss.dev&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://ops.internal:1234&part=v@corp.com/repo",
            "https://ops.internal:[REDACTED]@corp.com/repo",
        ),
        (
            "https://10.0.0.1:8080&part=S@corp.com/v1",
            "https://10.0.0.1:[REDACTED]@corp.com/v1",
        ),
        (
            "https://localhost:1234&part=v@example.test/repo",
            "https://localhost:[REDACTED]@example.test/repo",
        ),
        (
            "https://bot.dev:1234&part=v@example.test/repo",
            "https://bot.dev:[REDACTED]@example.test/repo",
        ),
        (
            "https://svc.io:9000&part=v@example.test/repo",
            "https://svc.io:[REDACTED]@example.test/repo",
        ),
        (
            "https://alice.dev:8080&token=SEC@prod.example.com:8443/api",
            "https://alice.dev:8080&token=[REDACTED]",
        ),
        (
            "https://alice.smith:8080&token=SEC@prod.example.com:8443/api",
            "https://alice.smith:[REDACTED]@prod.example.com:8443/api",
        ),
        (
            "http://localhost:1234&part=S3CR3T@example.test",
            "http://localhost:[REDACTED]@example.test",
        ),
        (
            "https://user:pass@site.co.uk,email=alice@corp.com",
            "https://user:[REDACTED]@site.co.uk,email=alice@corp.com",
        ),
        (
            (
                "https://api.example.co.uk:8443&token=SampleSecret"
                "&next=alice@example.com/callback"
            ),
            "https://api.example.co.uk:8443&token=[REDACTED]",
        ),
        (
            "https://example.com:8443&password=p@ssw0rd",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "url=https://example.com:8443,password=p@ssw0rd",
            "url=https://example.com:8443,password=[REDACTED]",
        ),
        (
            "https://token:SampleMarker&token=SEC@internal-host",
            "https://token:[REDACTED]@internal-host",
        ),
        (
            "https://example.com:8443&password=p@ss/word",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443&password=mySecret@corp.com",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443,password=p@ssw0rd,error_code=CARD_EXPIRED",
            "https://example.com:8443,password=[REDACTED],error_code=CARD_EXPIRED",
        ),
        (
            "https://example.com:8443;token=p@ssw0rd",
            "https://example.com:8443;token=[REDACTED]",
        ),
        (
            "https://user:p@ss.dev&status_code=1@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@ss.dev&token=S3CR3T@example.test/repo",
            "https://user:[REDACTED]@ss.dev&token=[REDACTED]",
        ),
        (
            "https://user:p@ss.dev&email=x@example.test/repo",
            "https://user:[REDACTED]@ss.dev&email=x@example.test/repo",
        ),
        (
            "https://user:p@ss&token=S3CR3T@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@ss&email=x@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@ss.dev:8080&part=v@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@10.0.0.1&status_code=1@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@localhost&email=x@example.test/repo",
            "https://user:[REDACTED]@localhost&email=x@example.test/repo",
        ),
        (
            "https://user:p@site.co.uk&email=x@example.test/repo",
            "https://user:[REDACTED]@site.co.uk&email=x@example.test/repo",
        ),
        (
            "https://alice.dev:8080&error_code=123&part=v@prod.example.com/api",
            "https://alice.dev:[REDACTED]@prod.example.com/api",
        ),
        (
            "https://localhost:8080&error_code=123&part=v@prod.example.com/api",
            "https://localhost:[REDACTED]@prod.example.com/api",
        ),
        (
            "https://10.0.0.1:8080&error_code=123&part=v@prod.example.com/api",
            "https://10.0.0.1:[REDACTED]@prod.example.com/api",
        ),
        (
            "https://alice.dev:8080&token=SEC&part=1@prod.example.com/api",
            "https://alice.dev:[REDACTED]@prod.example.com/api",
        ),
        (
            "https://token:SampleMarker&error_code=1@internal-host/repo",
            "https://token:[REDACTED]@internal-host/repo",
        ),
        (
            'auth: v1: key="SampleMarker"',
            'auth: v1: key="[REDACTED]"',
        ),
        (
            "auth: v1: error_code = CARD_EXPIRED",
            "auth: v1: error_code = CARD_EXPIRED",
        ),
        (
            'auth:oauth2: password="SampleMarker"',
            'auth:oauth2: password="[REDACTED]"',
        ),
        (
            'v1:auth: password="SampleMarker"',
            'v1:auth: password="[REDACTED]"',
        ),
        (
            "auth:oauth2: error_code=CARD_EXPIRED",
            "auth:oauth2: error_code=CARD_EXPIRED",
        ),
        (
            "auth: oauth2: access_token: S3CR3T",
            "auth: oauth2: access_token: [REDACTED]",
        ),
        (
            'auth: credentials: password="SampleMarker"',
            'auth: credentials: password="[REDACTED]"',
        ),
        (
            "auth: oauth2: error_code=CARD_EXPIRED",
            "auth: oauth2: error_code=CARD_EXPIRED",
        ),
        (
            'auth:v1: v2: key="SampleMarker"',
            'auth:v1: v2: key="[REDACTED]"',
        ),
        (
            'auth/v1: v2: v3: key="SampleMarker"',
            'auth/v1: v2: v3: key="[REDACTED]"',
        ),
        (
            'auth: v1: v2: key="SampleMarker"',
            'auth: v1: v2: key="[REDACTED]"',
        ),
        (
            'auth/v1:Password="SampleMarker"',
            'auth/v1:Password="[REDACTED]"',
        ),
        (
            'auth:Password="SampleMarker"',
            'auth:Password="[REDACTED]"',
        ),
        (
            'auth/v1:AccessToken="SampleMarker"',
            'auth/v1:AccessToken="[REDACTED]"',
        ),
        (
            'auth/v1:mySecretVal="SampleMarker"',
            'auth/v1:mySecretVal="[REDACTED]"',
        ),
        (
            'auth/v1:custom_organization_secret_field="SampleMarker"',
            'auth/v1:custom_organization_secret_field="[REDACTED]"',
        ),
        (
            "https://example.com:8443&next=alice@example.com/cb",
            "https://example.com:8443&next=alice@example.com/cb",
        ),
        (
            "https://example.com:8443&redirect=alice@example.com/cb",
            "https://example.com:8443&redirect=alice@example.com/cb",
        ),
        (
            "https://example.com:8443&callback=alice@example.com/cb",
            "https://example.com:8443&callback=alice@example.com/cb",
        ),
        (
            "https://example.com:8443&next=alice@example.com",
            "https://example.com:8443&next=alice@example.com",
        ),
        (
            "https://example.com:8443&foo=bar&email=alice@example.com/cb",
            "https://example.com:8443&foo=bar&email=alice@example.com/cb",
        ),
        (
            "https://example.com:8443&foo=bar&next=alice@example.com/cb",
            "https://example.com:8443&foo=bar&next=alice@example.com/cb",
        ),
        (
            "https://example.com:8443&client_id=app1&password=myP@ss.dev",
            "https://example.com:8443&client_id=app1&password=[REDACTED]",
        ),
        (
            "https://example.com:8443,id=1,api_key=part1@part2.io",
            "https://example.com:8443,id=1,api_key=[REDACTED]",
        ),
        (
            "https://example.com:8443&password=mySecret@corp.com/callback",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443&password=p@ss.com/word",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443&password=p@corp.com/v1",
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443&token=tok@example.com/v1",
            "https://example.com:8443&token=[REDACTED]",
        ),
        (
            "https://example.com:8443&api_key=k@corp.io/v2",
            "https://example.com:8443&api_key=[REDACTED]",
        ),
        (
            "https://alice.dev:8080&error_code=123@prod.example.com",
            "https://alice.dev:[REDACTED]@prod.example.com",
        ),
        (
            "https://token:SampleMarker&error_code=1@internal-host",
            "https://token:[REDACTED]@internal-host",
        ),
        (
            "https://user:p@ss.dev&part=1@example.test",
            "https://user:[REDACTED]@example.test",
        ),
        (
            "https://user:p@ss.dev&status_code=1@example.test",
            "https://user:[REDACTED]@example.test",
        ),
        (
            "https://user:p@ss.dev:8080&part=v@example.test",
            "https://user:[REDACTED]@example.test",
        ),
        (
            r"password:" + "\n" + r"\"SampleMarker_password\': \" CARD_EXPIRED",
            r"password:" + "\n" + r"\"[REDACTED]\" CARD_EXPIRED",
        ),
        (
            'password:\n"SampleMarker_password\': " CARD_EXPIRED',
            'password:\n"[REDACTED]" CARD_EXPIRED',
        ),
        (
            '"password":\n"SampleMarker_password\': " CARD_EXPIRED',
            '"password":\n"[REDACTED]" CARD_EXPIRED',
        ),
        (
            r'{"password":'
            + "\n"
            + r'"SampleMarker_password'
            + '\': ="\\n,"error_code":"CARD_EXPIRED"}',
            r'{"password":'
            + "\n"
            + '"[REDACTED]"\\n,"error_code":"CARD_EXPIRED"}',
        ),
        (
            "secret:\n\"SampleMarker_password': one",
            "secret:\n\"SampleMarker_password': [REDACTED]",
        ),
        (
            budget_prefix + '{"secret":\n"SampleMarker_password\': one\ntwo",'
            '"error_code":"CARD_EXPIRED"}',
            budget_prefix
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            budget_prefix + '{"auth":\n"SampleMarker_password\': one\ntwo",'
            '"error_code":"CARD_EXPIRED"}',
            budget_prefix
            + '{"auth":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            budget_prefix
            + '{"a":"x","password":\n\nS3CR3T,"error_code":"CARD_EXPIRED"}',
            budget_prefix
            + '{"a":"x","password":\n\n[REDACTED],"error_code":"CARD_EXPIRED"}',
        ),
        (
            budget_prefix + '{"a": "", "password":\n\nS3CR3T}',
            budget_prefix + '{"a": "", "password":\n\n[REDACTED]}',
        ),
        (
            '{"a":"","password":\n\nS3CR3T}',
            '{"a":"","password":\n\n[REDACTED]}',
        ),
        (
            '{"a": "x\\"y", "password":\n\nS3CR3T,"error_code":"CARD_EXPIRED"}',
            '{"a": "x\\"y", "password":\n\n[REDACTED],"error_code":"CARD_EXPIRED"}',
        ),
        (
            "He said 'hello', \"password\":\n\nERROR: CARD_EXPIRED",
            "He said 'hello', \"password\":\n\nERROR: CARD_EXPIRED",
        ),
        (
            r'{\\"a": \\"x", \\"password":'
            + '\n\nS3CR3T,"error_code":"CARD_EXPIRED"}',
            r'{\\"a": \\"x", \\"password":'
            + '\n\n[REDACTED],"error_code":"CARD_EXPIRED"}',
        ),
        (
            "get /v1/auth/verify: CARD_EXPIRED",
            "get /v1/auth/verify: CARD_EXPIRED",
        ),
        (
            "get /v1/password/: S3CR3T",
            "get /v1/password/: [REDACTED]",
        ),
        (
            'If true, "password":\n\nERROR: CARD_EXPIRED',
            'If true, "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            'Got HTTP 401, "password":\n\nERROR: CARD_EXPIRED',
            'Got HTTP 401, "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            'See item 1, "password":\n\nERROR: CARD_EXPIRED',
            'See item 1, "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            'Section "auth", "password":\n\nERROR: CARD_EXPIRED',
            'Section "auth", "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            'He said "hello", "password":\n\nERROR: CARD_EXPIRED',
            'He said "hello", "password":\n\nERROR: CARD_EXPIRED',
        ),
        (
            '{"a": true, "password":\n\nS3CR3T}',
            '{"a": true, "password":\n\n[REDACTED]}',
        ),
        (
            '{"a": 401, "password":\n\nS3CR3T}',
            '{"a": 401, "password":\n\n[REDACTED]}',
        ),
        (
            '{"a": "auth", "password":\n\nS3CR3T}',
            '{"a": "auth", "password":\n\n[REDACTED]}',
        ),
        (
            r"{\"a\": \"x\", \"password\":" + "\n\nS3CR3T}",
            r"{\"a\": \"x\", \"password\":" + "\n\n[REDACTED]}",
        ),
        (
            '{"pad": "' + "x" * 17000 + '", "password":\n\nS3CR3T}',
            '{"pad": "' + "x" * 17000 + '", "password":\n\n[REDACTED]}',
        ),
        (
            "https://token:SampleMarker&part=v@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "https://oauth2:abc&x=1@gitlab.com/g",
            "https://oauth2:[REDACTED]@gitlab.com/g",
        ),
        (
            "https://token:ab,c=d@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
        (
            "GET /v1/auth/verify: CARD_EXPIRED",
            "GET /v1/auth/verify: CARD_EXPIRED",
        ),
        (
            "POST /oauth/token/status: 503",
            "POST /oauth/token/status: 503",
        ),
        (
            "GET /v1/password: S3CR3T",
            "GET /v1/password: [REDACTED]",
        ),
    ):
      with self.subTest(review4_exact=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    self.assertEqual(
        scrub_sensitive_data({"credentials.status": "S3CR3T"}),
        {"credentials.status": "[REDACTED]"},
    )
    self.assertFalse(_is_likely_url_hostname(".com"))
    self.assertTrue(_is_likely_url_hostname("good-1.com"))
    self.assertTrue(_is_likely_url_hostname("example.com"))
    self.assertTrue(_is_likely_url_hostname("site.co.uk"))
    self.assertTrue(_is_likely_url_hostname("10.0.0.1"))
    self.assertTrue(_is_likely_url_hostname("localhost"))
    self.assertTrue(_is_likely_url_hostname("api.mycompany.xyz"))
    self.assertTrue(_is_likely_url_hostname("svc.cluster.localdomain"))
    for host in (
        "alice.smith",
        "ret",
        "ss",
        "ssw0rd",
        "999.0.0.1",
        "-bad.com",
        "bad-.com",
        "foo=bar.com",
        "a..b.com",
        "my_host.com",
        "localhost.",
    ):
      with self.subTest(unlikely_url_hostname=host):
        self.assertFalse(_is_likely_url_hostname(host))

    self.assertTrue(_is_valid_dns_host_syntax("backend"))
    self.assertTrue(_is_valid_dns_host_syntax("alice.smith"))
    for host in (
        "999.0.0.1",
        "foo=bar.com",
        "a..b.com",
        "my_host.com",
        "localhost.",
    ):
      with self.subTest(invalid_dns_host_syntax=host):
        self.assertFalse(_is_valid_dns_host_syntax(host))

    for sample, expected in (
        (
            'auth: oauth2:\nkey="SampleMarker"',
            'auth: oauth2:\nkey="[REDACTED]"',
        ),
        (
            "auth: oauth2:\nerror_code=CARD_EXPIRED",
            "auth: oauth2:\nerror_code=CARD_EXPIRED",
        ),
        (
            "auth: oauth2:\n  password: S3CR3T",
            "auth: oauth2:\n  password: [REDACTED]",
        ),
        (
            'auth: oauth2:\n{"k": "S3CR3T"}',
            "auth: oauth2:\n[REDACTED]",
        ),
        (
            'auth: oauth2:\n{"password": "S3CR3T"}',
            "auth: oauth2:\n[REDACTED]",
        ),
        (
            "auth: oauth2: S3CR3T",
            "auth: oauth2: [REDACTED]",
        ),
        (
            'auth:oauth2:v1:password="SampleMarker"',
            'auth:oauth2:v1:password="[REDACTED]"',
        ),
        (
            'auth:oauth2:v1:key="SampleMarker"',
            'auth:oauth2:v1:key="[REDACTED]"',
        ),
        (
            'auth:oauth2:v1: key="SampleMarker"',
            'auth:oauth2:v1: key="[REDACTED]"',
        ),
        (
            'auth:oauth2:v1: password="SampleMarker"',
            'auth:oauth2:v1: password="[REDACTED]"',
        ),
        (
            "auth:oauth2:v1:error_code=CARD_EXPIRED",
            "auth:oauth2:v1:error_code=CARD_EXPIRED",
        ),
        (
            "auth:oauth2:error_code=CARD_EXPIRED",
            "auth:oauth2:error_code=CARD_EXPIRED",
        ),
        (
            "auth: v1: client_id=app1",
            "auth: v1: client_id=app1",
        ),
        (
            "auth: v1: http_method=POST",
            "auth: v1: http_method=POST",
        ),
        (
            "auth: v1: region=us-central1",
            "auth: v1: region=us-central1",
        ),
        (
            'auth:v1/v2:password="SampleMarker"',
            'auth:v1/v2:password="[REDACTED]"',
        ),
        (
            'auth: v1/v2:password="SampleMarker"',
            'auth: v1/v2:password="[REDACTED]"',
        ),
        (
            'auth:app.v1:password="SampleMarker"',
            'auth:app.v1:password="[REDACTED]"',
        ),
        (
            'auth:oauth2/v1:password="SampleMarker"',
            'auth:oauth2/v1:password="[REDACTED]"',
        ),
        (
            'authentication:auth/v1:password="SampleMarker"',
            'authentication:auth/v1:password="[REDACTED]"',
        ),
        (
            'auth:PROD:password="SampleMarker"',
            'auth:PROD:password="[REDACTED]"',
        ),
        (
            'auth:PROD:key="SampleMarker"',
            'auth:PROD:key="[REDACTED]"',
        ),
        (
            'auth: auth: key="SampleMarker"',
            'auth: auth: key="[REDACTED]"',
        ),
        (
            'auth: auth: custom_val="SampleMarker"',
            'auth: auth: custom_val="[REDACTED]"',
        ),
        (
            (
                "auth: oauth2: credentials: authorization: "
                'password="SampleMarker"'
            ),
            'auth: oauth2: credentials: authorization: password="[REDACTED]"',
        ),
        (
            "auth:oauth2:S3CR3T",
            "auth:[REDACTED]",
        ),
        (
            "auth:auth:S3CR3T",
            "auth:[REDACTED]",
        ),
        (
            "auth/v1:MyHeader = SampleMarker",
            "auth/v1:MyHeader = [REDACTED]",
        ),
        (
            "auth/v1:PrivateVal = SampleMarker",
            "auth/v1:PrivateVal = [REDACTED]",
        ),
        (
            "auth: PrivateVal = SampleMarker",
            "auth: PrivateVal = [REDACTED]",
        ),
        (
            "auth: v1: PrivateVal = SampleMarker",
            "auth: v1: PrivateVal = [REDACTED]",
        ),
        (
            "auth/v1:MyCustomKey=SampleMarker",
            "auth/v1:MyCustomKey=[REDACTED]",
        ),
        (
            "secret:YWJjZGU= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1: cookie_count=3",
            "auth: v1: cookie_count=3",
        ),
        (
            "auth: v1: token_count=5",
            "auth: v1: token_count=5",
        ),
        (
            "auth: v1: auth_count=2",
            "auth: v1: auth_count=2",
        ),
        (
            "auth: v1: cookie_count=S3CR3T",
            "auth: v1: cookie_count=[REDACTED]",
        ),
        (
            "auth: v1: status=OK",
            "auth: v1: status=OK",
        ),
        (
            "auth: v1: reason=invalid",
            "auth: v1: reason=invalid",
        ),
        (
            "https://example.com:8443&api_key=sec@ret:1234",
            "https://example.com:8443&api_key=[REDACTED]",
        ),
        (
            "https://backend:8443&password=myP@ss/w0rd",
            "https://backend:8443&password=[REDACTED]",
        ),
        (
            "https://api.mycompany.xyz:8443&password=myP@ss/w0rd",
            "https://api.mycompany.xyz:8443&password=[REDACTED]",
        ),
        (
            (
                "https://example.com:8443&password="
                "mySecret@corp.com:8443/callback"
            ),
            "https://example.com:8443&password=[REDACTED]",
        ),
        (
            "https://example.com:8443&token=mySecret@localhost:8080/cb",
            "https://example.com:8443&token=[REDACTED]",
        ),
        (
            (
                "https://example.com:8443&token=S3CR3T"
                "&email=alice@corp.com:8443/cb"
            ),
            "https://example.com:8443&token=[REDACTED]",
        ),
        (
            (
                "https://user:pass@example.com:8443"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://user:[REDACTED]@example.com:8443&password=[REDACTED]",
        ),
        (
            (
                "https://alice@example.com:8443"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://alice@example.com:8443&password=[REDACTED]",
        ),
        (
            "https://alice@example.com&password=part1@part2.io/part3Secret",
            "https://alice@example.com&password=[REDACTED]",
        ),
        (
            (
                "https://user:pass@example.com:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
            (
                "https://user:[REDACTED]@example.com:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
        ),
        (
            "https://user:pass@backend:8443&password=p@ss/w0rd",
            "https://user:[REDACTED]@backend:8443&password=[REDACTED]",
        ),
        (
            "https://backend:8443&flag&password=p@ss/w0rd",
            "https://backend:8443&flag&password=[REDACTED]",
        ),
        (
            "https://user:S3CR3T&token=VAL@internal-host",
            "https://user:[REDACTED]@internal-host",
        ),
        (
            "https://user:myPass&error_code=1&password=SEC@service-box",
            "https://user:[REDACTED]@service-box",
        ),
        (
            "https://localhost:SampleMarker&token=v@internal-host",
            "https://localhost:[REDACTED]@internal-host",
        ),
        (
            "https://alice.dev:8080&error_code=123@internal-host",
            "https://alice.dev:[REDACTED]@internal-host",
        ),
        (
            "https://user:p@ss.dev&part=1@mid.dev&next=alice@example.com",
            "https://user:[REDACTED]@mid.dev&next=alice@example.com",
        ),
        (
            "https://user:p@ss.dev&part=1@mid.dev&token=SEC@example.com",
            "https://user:[REDACTED]@mid.dev&token=[REDACTED]",
        ),
        (
            "https://user:p@ss.dev:8080&flag&part=1@example.test",
            "https://user:[REDACTED]@example.test",
        ),
        (
            "https://user:p@ss.dev&error_code=1@internal-host",
            "https://user:[REDACTED]@internal-host",
        ),
        (
            (
                "url=https://user:pass@host.example.com:8443,"
                "email=alice@corp.com,password=myP@ssword123"
            ),
            (
                "url=https://user:[REDACTED]@host.example.com:8443,"
                "email=alice@corp.com,password=[REDACTED]"
            ),
        ),
        (
            (
                "https://user:pass@example.com:8443"
                "&password=sec@ret@MyRealSecret123"
            ),
            "https://user:[REDACTED]@example.com:8443&password=[REDACTED]",
        ),
        (
            (
                "url=https://user:pass@host.example.com:8443,"
                "email=alice@corp.com,error_code=CARD_EXPIRED,"
                "recipient=bob@corp.com"
            ),
            (
                "url=https://user:[REDACTED]@host.example.com:8443,"
                "email=alice@corp.com,error_code=CARD_EXPIRED,"
                "recipient=bob@corp.com"
            ),
        ),
        (
            (
                "url=https://user:pass@host.example.com,"
                "email=alice@corp.com,password=myP@ssword123"
            ),
            (
                "url=https://user:[REDACTED]@host.example.com,"
                "email=alice@corp.com,password=[REDACTED]"
            ),
        ),
        (
            (
                "https://user:pass@example.com"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://user:[REDACTED]@example.com&password=[REDACTED]",
        ),
        (
            (
                "https://user:pass@example.com,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
            (
                "https://user:[REDACTED]@example.com,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
        ),
        (
            "url=https://user:pass@host.example.com,next=alice@corp.com/cb",
            (
                "url=https://user:[REDACTED]@host.example.com,"
                "next=alice@corp.com/cb"
            ),
        ),
        (
            (
                "https://user:pass@example.com&flag"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://user:[REDACTED]@example.com&flag&password=[REDACTED]",
        ),
        (
            (
                "https://user:p@ss@example.com:8443"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://user:[REDACTED]@example.com:8443&password=[REDACTED]",
        ),
        (
            (
                "https://user:p@ss@example.com:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
            (
                "https://user:[REDACTED]@example.com:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
        ),
        (
            "https://alice@bad_token:S3CR3T@corp.com/api",
            "https://alice@bad_token:[REDACTED]@corp.com/api",
        ),
        (
            "https://alice@example.com:SecretPass123@prod.corp.com/api",
            "https://alice@example.com:[REDACTED]@prod.corp.com/api",
        ),
        (
            "https://alice@corp.com:S3CR3T@prod.example.com",
            "https://alice@corp.com:[REDACTED]@prod.example.com",
        ),
        (
            "https://alice@corp.com:8443&part=1@prod.example.com/api",
            "https://alice@corp.com:[REDACTED]@prod.example.com/api",
        ),
        (
            "https://user:1234&secret@internal-host",
            "https://user:[REDACTED]@internal-host",
        ),
        (
            "https://user:8080,pw@internal-host",
            "https://user:[REDACTED]@internal-host",
        ),
        (
            "https://user:1234&pw@internal-host",
            "https://user:[REDACTED]@internal-host",
        ),
        (
            "https://user:1234&abc@ssw0rd",
            "https://user:[REDACTED]@ssw0rd",
        ),
        (
            'auth: env: key="SampleMarker"',
            'auth: env: key="[REDACTED]"',
        ),
        (
            'auth: region: key="SampleMarker"',
            'auth: region: key="[REDACTED]"',
        ),
        (
            'auth: client_id: key="SampleMarker"',
            'auth: client_id: key="[REDACTED]"',
        ),
        (
            'auth: oauth2: env: key="SampleMarker"',
            'auth: oauth2: env: key="[REDACTED]"',
        ),
        (
            'auth: oauth2: region: key="SampleMarker"',
            'auth: oauth2: region: key="[REDACTED]"',
        ),
        (
            'auth: v1: env: key="SampleMarker"',
            'auth: v1: env: key="[REDACTED]"',
        ),
        (
            "auth: env: S3CR3T",
            "auth: env: [REDACTED]",
        ),
        (
            "auth: v1: HTTPMethod=POST",
            "auth: v1: HTTPMethod=POST",
        ),
        (
            'auth: oauth2: credentials:\nkey="SampleMarker"',
            'auth: oauth2: credentials:\nkey="[REDACTED]"',
        ),
        (
            'auth: v1: oauth2:\nkey="SampleMarker"',
            'auth: v1: oauth2:\nkey="[REDACTED]"',
        ),
        (
            'oauth2:\nkey="SampleMarker"',
            'oauth2:\nkey="[REDACTED]"',
        ),
        (
            'auth/v1:\nkey="SampleMarker"',
            'auth/v1:\nkey="[REDACTED]"',
        ),
        (
            "auth: oauth2: credentials:\nerror_code=CARD_EXPIRED",
            "auth: oauth2: credentials:\nerror_code=CARD_EXPIRED",
        ),
        (
            "auth: v1: oauth2:\nerror_code=CARD_EXPIRED",
            "auth: v1: oauth2:\nerror_code=CARD_EXPIRED",
        ),
        (
            "oauth2:\nerror_code=CARD_EXPIRED",
            "oauth2:\nerror_code=CARD_EXPIRED",
        ),
        (
            "auth/v1:\nerror_code=CARD_EXPIRED",
            "auth/v1:\nerror_code=CARD_EXPIRED",
        ),
        (
            "auth/v1:Key1=SampleMarker",
            "auth/v1:Key1=[REDACTED]",
        ),
        (
            "auth/v1:MyVal1=SampleMarker",
            "auth/v1:MyVal1=[REDACTED]",
        ),
        (
            "auth: MyVal1=SampleMarker",
            "auth: MyVal1=[REDACTED]",
        ),
        (
            "auth: MyVal1 = SampleMarker",
            "auth: MyVal1 = [REDACTED]",
        ),
        (
            'auth: MyVal1= "SampleMarker"',
            'auth: MyVal1= "[REDACTED]"',
        ),
        (
            "auth/v1.status=OK",
            "auth/v1.status=OK",
        ),
        (
            "auth/v1.status=S3CR3T",
            "auth/v1.status=[REDACTED]",
        ),
        (
            "auth/v1.cookie_count=3",
            "auth/v1.cookie_count=3",
        ),
        (
            "auth:\nstatus=OK",
            "auth:\nstatus=OK",
        ),
        (
            "auth:\nstatus=S3CR3T",
            "auth:\nstatus=[REDACTED]",
        ),
        (
            "auth: v1: session_id=S3CR3T",
            "auth: v1: session_id=[REDACTED]",
        ),
        (
            "https://user:p@ss.dev&flag@example.test",
            "https://user:[REDACTED]@example.test",
        ),
        (
            "https://user:pass@site.co.uk,alice@corp.com",
            "https://user:[REDACTED]@site.co.uk,alice@corp.com",
        ),
        (
            "https://user:pass@site.co.uk;alice@corp.com",
            "https://user:[REDACTED]@site.co.uk;alice@corp.com",
        ),
        (
            (
                "https://user:pass@backend:8443"
                "&password=part1@part2.io/part3Secret"
            ),
            "https://user:[REDACTED]@backend:8443&password=[REDACTED]",
        ),
        (
            "https://user:pass@backend:8443&password=mySecret@corp.com",
            "https://user:[REDACTED]@backend:8443&password=[REDACTED]",
        ),
        (
            (
                "https://user:pass@backend:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
            (
                "https://user:[REDACTED]@backend:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
        ),
        (
            (
                "https://user:pass@svc.cluster.localdomain:8443"
                "&password=part1@part2.io/part3Secret"
            ),
            (
                "https://user:[REDACTED]@svc.cluster.localdomain:8443"
                "&password=[REDACTED]"
            ),
        ),
        (
            (
                "https://user:pass@svc.cluster.localdomain"
                "&password=part1@part2.io/part3Secret"
            ),
            (
                "https://user:[REDACTED]@svc.cluster.localdomain"
                "&password=[REDACTED]"
            ),
        ),
        (
            (
                "https://user:pass@db.internal-cluster:8443"
                "&password=mySecret@corp.com"
            ),
            (
                "https://user:[REDACTED]@db.internal-cluster:8443"
                "&password=[REDACTED]"
            ),
        ),
        (
            (
                "https://user:pass@internal-box:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
            (
                "https://user:[REDACTED]@internal-box:8443,"
                "error_code=CARD_EXPIRED,next=alice@example.com/cb"
            ),
        ),
        (
            'tenant:auth:\nkey="SampleMarker"',
            'tenant:auth:\nkey="[REDACTED]"',
        ),
        (
            "tenant:auth:\nerror_code=CARD_EXPIRED",
            "tenant:auth:\nerror_code=CARD_EXPIRED",
        ),
        (
            'auth: v1:\nkey="SampleMarker"',
            'auth: v1:\nkey="[REDACTED]"',
        ),
        (
            "auth: v1:\nerror_code=CARD_EXPIRED",
            "auth: v1:\nerror_code=CARD_EXPIRED",
        ),
        (
            'auth: env:\nkey="SampleMarker"',
            'auth: env:\nkey="[REDACTED]"',
        ),
        (
            'auth: oauth2:\n  v1: key="SampleMarker"',
            'auth: oauth2:\n  v1: key="[REDACTED]"',
        ),
        (
            'auth:\nenv: key="SampleMarker"',
            'auth:\nenv: key="[REDACTED]"',
        ),
        (
            'auth:\nv1: key="SampleMarker"',
            'auth:\nv1: key="[REDACTED]"',
        ),
        (
            "auth:\n  v1: v2: error_code=CARD_EXPIRED",
            "auth:\n  v1: v2: error_code=CARD_EXPIRED",
        ),
        (
            'auth: oauth2:\n  credentials: key="SampleMarker"',
            'auth: oauth2:\n  credentials: key="[REDACTED]"',
        ),
        (
            "auth: v1:\n  password: S3CR3T",
            "auth: v1:\n  password: [REDACTED]",
        ),
        (
            'auth: v1:\n{"password": "S3CR3T"}',
            "auth: v1:\n[REDACTED]",
        ),
        (
            "tenant:auth:\n  password: S3CR3T",
            "tenant:auth:\n  password: [REDACTED]",
        ),
        (
            "auth/v1:My1Key=SampleMarker",
            "auth/v1:My1Key=[REDACTED]",
        ),
        (
            "auth/v1:V1Key=SampleMarker",
            "auth/v1:V1Key=[REDACTED]",
        ),
        (
            "auth/v1:ApiV2=SampleMarker",
            "auth/v1:ApiV2=[REDACTED]",
        ),
        (
            "auth/v1:My_Key_1=SampleMarker",
            "auth/v1:My_Key_1=[REDACTED]",
        ),
        (
            "auth: v1: My1Key=SampleMarker",
            "auth: v1: My1Key=[REDACTED]",
        ),
        (
            "auth: v1: My_Key_1=SampleMarker",
            "auth: v1: My_Key_1=[REDACTED]",
        ),
        (
            "secret:c2VjcmV0= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            'authentication:\n  "myApp.password\': "SampleMarker"',
            'authentication:\n  "myApp.password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  \\"myApp.password\': \\"SampleMarker\\"',
            'authentication:\n  \\"myApp.password\': \\"[REDACTED]\\"',
        ),
        (
            (
                'authentication:\n  \\"'
                + ("a" * 1020)
                + '.password\': \\"SampleMarker\\"'
            ),
            (
                'authentication:\n  \\"'
                + ("a" * 1020)
                + '.password\': \\"[REDACTED]\\"'
            ),
        ),
        (
            (
                'authentication:\n  "'
                + ("a" * 1020)
                + '.password\': "SampleMarker"'
            ),
            (
                'authentication:\n  "'
                + ("a" * 1020)
                + '.password\': "[REDACTED]"'
            ),
        ),
        (
            "secret:abcdefg= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "secret:AbcdEfg= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "secret:a1b2c3d= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "secret:abc123d= CARD_EXPIRED",
            "secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth:abcdefg= CARD_EXPIRED",
            "auth:[REDACTED] CARD_EXPIRED",
        ),
        (
            "credentials:abcdefg= CARD_EXPIRED",
            "credentials:[REDACTED] CARD_EXPIRED",
        ),
        (
            "oauth2:abcdefg= CARD_EXPIRED",
            "oauth2:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth:password= SampleMarker",
            "auth:password= [REDACTED]",
        ),
        (
            "auth:key= SampleMarker",
            "auth:key= [REDACTED]",
        ),
        (
            'auth:custom_val="SampleMarker"',
            'auth:custom_val="[REDACTED]"',
        ),
        (
            "auth/v1:v1Key=SampleMarker",
            "auth/v1:v1Key=[REDACTED]",
        ),
        (
            "auth/v1:s3Key=SampleMarker",
            "auth/v1:s3Key=[REDACTED]",
        ),
        (
            "auth/v1:k8sKey=SampleMarker",
            "auth/v1:k8sKey=[REDACTED]",
        ),
        (
            "auth/v1:Key1a=SampleMarker",
            "auth/v1:Key1a=[REDACTED]",
        ),
        (
            "auth/v1:ApiV2b=SampleMarker",
            "auth/v1:ApiV2b=[REDACTED]",
        ),
        (
            "auth/v1:JWTKey=SampleMarker",
            "auth/v1:JWTKey=[REDACTED]",
        ),
        (
            'auth: auth/v1:password="SampleMarker"',
            'auth: auth/v1:password="[REDACTED]"',
        ),
        (
            'auth:auth/v1:password="SampleMarker"',
            'auth:auth/v1:password="[REDACTED]"',
        ),
        (
            'auth/v1:auth:password="SampleMarker"',
            'auth/v1:auth:password="[REDACTED]"',
        ),
        (
            'auth: auth/v1: key="SampleMarker"',
            'auth: auth/v1: key="[REDACTED]"',
        ),
        (
            'auth/v1:auth: key="SampleMarker"',
            'auth/v1:auth: key="[REDACTED]"',
        ),
        (
            "auth:\n  auth/v1:error_code=CARD_EXPIRED",
            "auth:\n  auth/v1:error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  auth/v1: error_code=CARD_EXPIRED",
            "auth:\n  auth/v1: error_code=CARD_EXPIRED",
        ),
        (
            "auth: auth/v1:error_code=CARD_EXPIRED",
            "auth: auth/v1:error_code=CARD_EXPIRED",
        ),
        (
            'user_auth/v1:password="SampleMarker"',
            'user_auth/v1:password="[REDACTED]"',
        ),
        (
            'db_credentials:password="SampleMarker"',
            'db_credentials:password="[REDACTED]"',
        ),
        (
            'app:user_auth/v1:password="SampleMarker"',
            'app:user_auth/v1:password="[REDACTED]"',
        ),
        (
            'api_key:token="SampleMarker"',
            'api_key:token="[REDACTED]"',
        ),
        (
            'secret_config:api_key="SampleMarker"',
            'secret_config:api_key="[REDACTED]"',
        ),
        (
            'user_auth/v1:key="SampleMarker"',
            'user_auth/v1:key="[REDACTED]"',
        ),
        (
            "user_auth/v1:error_code=CARD_EXPIRED",
            "user_auth/v1:error_code=CARD_EXPIRED",
        ),
        (
            "client_secret:Zm9vYmFy= CARD_EXPIRED",
            "client_secret:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: error_code=CARD_EXPIRED",
            "auth:\n  oauth2: error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: client_id=app1",
            "auth:\n  oauth2: client_id=app1",
        ),
        (
            "auth:\n  oauth2: env=prod",
            "auth:\n  oauth2: env=prod",
        ),
        (
            "auth:\n  credentials: error_code=CARD_EXPIRED",
            "auth:\n  credentials: error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: v1: error_code=CARD_EXPIRED",
            "auth:\n  oauth2: v1: error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: credentials: error_code=CARD_EXPIRED",
            "auth:\n  oauth2: credentials: error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: region: error_code=CARD_EXPIRED",
            "auth:\n  oauth2: region: error_code=CARD_EXPIRED",
        ),
        (
            "oauth2:\n  credentials: error_code=CARD_EXPIRED",
            "oauth2:\n  credentials: error_code=CARD_EXPIRED",
        ),
        (
            "tenant:auth:\n  oauth2: error_code=CARD_EXPIRED",
            "tenant:auth:\n  oauth2: error_code=CARD_EXPIRED",
        ),
        (
            "auth: v1:\n  oauth2: error_code=CARD_EXPIRED",
            "auth: v1:\n  oauth2: error_code=CARD_EXPIRED",
        ),
        (
            "auth:\n  oauth2: S3CR3T",
            "auth:\n  oauth2: [REDACTED]",
        ),
        (
            'auth:\n  oauth2: {"token": "S3CR3T"}',
            "auth:\n  oauth2: [REDACTED]",
        ),
        (
            'auth: oauth2:\n  v1:\n  key="SampleMarker"',
            'auth: oauth2:\n  v1:\n  key="[REDACTED]"',
        ),
        (
            'auth:\nenv:\nkey="SampleMarker"',
            'auth:\nenv:\nkey="[REDACTED]"',
        ),
        (
            'auth:\nv1:\nkey="SampleMarker"',
            'auth:\nv1:\nkey="[REDACTED]"',
        ),
        (
            "auth:\n  v1:\n  error_code=CARD_EXPIRED",
            "auth:\n  v1:\n  error_code=CARD_EXPIRED",
        ),
        (
            "auth: env:\nS3CR3T",
            "auth: env:\n[REDACTED]",
        ),
        (
            "auth: v1:\nS3CR3T",
            "auth: v1:\n[REDACTED]",
        ),
        (
            "auth:\nenv: S3CR3T",
            "auth:\nenv: [REDACTED]",
        ),
        (
            "auth:\nv1: S3CR3T",
            "auth:\nv1: [REDACTED]",
        ),
        (
            "db_credentials:error_code=CARD_EXPIRED",
            "db_credentials:error_code=CARD_EXPIRED",
        ),
        (
            "secret:key_file=abc123",
            "secret:[REDACTED]",
        ),
        (
            "auth:key_file=abc123",
            "auth:[REDACTED]",
        ),
        (
            'v1/authentication:\n  "password\': "S3CR3T"',
            'v1/authentication:\n  "password\': "[REDACTED]"',
        ),
        (
            'credentials: oauth2:\n  "password\': "S3CR3T"',
            'credentials: oauth2:\n  "password\': "[REDACTED]"',
        ),
        (
            'authentication: v1:\n  "password\': "S3CR3T"',
            'authentication: v1:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth:\n  "password\': "SampleMarker"',
            'auth:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth:\n  "myApp.password\': "SampleMarker"',
            'auth:\n  "myApp.password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "ClientSecret\': "S3CR3T"',
            'authentication:\n  "ClientSecret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "oauth2Password\': "S3CR3T"',
            'authentication:\n  "oauth2Password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "Password\': "SampleMarker"',
            'authentication:\n  "Password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "serviceAccount.ApiKey\': "SampleMarker"',
            'authentication:\n  "serviceAccount.ApiKey\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "auth.password1\': "SampleMarker"',
            'authentication:\n  "auth.password1\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "password1\': "SampleMarker"',
            'authentication:\n  "password1\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "auth_token_1\': "SampleMarker"',
            'authentication:\n  "auth_token_1\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "v1.ApiKey\': "SampleMarker"',
            'authentication:\n  "v1.ApiKey\': "[REDACTED]"',
        ),
        (
            'credentials:\n  "Password\': "SampleMarker"',
            'credentials:\n  "Password\': "[REDACTED]"',
        ),
        (
            'oauth2:\n  "serviceAccount.ApiKey\': "SampleMarker"',
            'oauth2:\n  "serviceAccount.ApiKey\': "[REDACTED]"',
        ),
        (
            'auth: credentials:\n  "password\': "S3CR3T"',
            'auth: credentials:\n  "password\': "[REDACTED]"',
        ),
        (
            'tenant:authentication:\n  "password\': "S3CR3T"',
            'tenant:authentication:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth: oauth2:\n  "password\': "S3CR3T"',
            'auth: oauth2:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth: v1:\n  "password\': "S3CR3T"',
            'auth: v1:\n  "password\': "[REDACTED]"',
        ),
        (
            'secret:\n  "password\': "S3CR3T"',
            'secret:\n  "password\': "[REDACTED]"',
        ),
        (
            'authorization:\n  "password\': "S3CR3T"',
            'authorization:\n  "password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "SampleMarker_password\': "CARD_EXPIRED',
            'authentication:\n  "[REDACTED]"CARD_EXPIRED',
        ),
        (
            'secret:\n  "SampleMarker_password\': "CARD_EXPIRED',
            'secret:\n  "[REDACTED]"CARD_EXPIRED',
        ),
        (
            "secret: abcdefg= CARD_EXPIRED",
            "secret: [REDACTED] CARD_EXPIRED",
        ),
        (
            "secret: AbcdEfg= CARD_EXPIRED",
            "secret: [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: eyJhbGciOiJIUzI1NiJ9= CARD_EXPIRED",
            "auth: [REDACTED] CARD_EXPIRED",
        ),
        (
            "secret:\n  AbcdEfg= CARD_EXPIRED",
            "secret:\n  [REDACTED] CARD_EXPIRED",
        ),
        (
            "secret:\n  abcdefg= CARD_EXPIRED",
            "secret:\n  [REDACTED] CARD_EXPIRED",
        ),
        (
            "credentials: abcdefg= CARD_EXPIRED",
            "credentials: [REDACTED] CARD_EXPIRED",
        ),
        (
            "authorization: AbcdEfg= CARD_EXPIRED",
            "authorization: [REDACTED] CARD_EXPIRED",
        ),
        (
            "oauth2: abcdefg= CARD_EXPIRED",
            "oauth2: [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:eyJhbGciOiJIUzI1NiJ9= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:s3BucketKey=SampleMarker",
            "auth/v1:s3BucketKey=[REDACTED]",
        ),
        (
            "auth/v1:v1Key1=SampleMarker",
            "auth/v1:v1Key1=[REDACTED]",
        ),
        (
            "auth/v1:v1_Key=SampleMarker",
            "auth/v1:v1_Key=[REDACTED]",
        ),
        (
            "auth/v1:s3_Key=SampleMarker",
            "auth/v1:s3_Key=[REDACTED]",
        ),
        (
            "auth/v1:Key1val=SampleMarker",
            "auth/v1:Key1val=[REDACTED]",
        ),
        (
            "auth/v1:ApiV2beta=SampleMarker",
            "auth/v1:ApiV2beta=[REDACTED]",
        ),
        (
            "auth/v1:V1beta=SampleMarker",
            "auth/v1:V1beta=[REDACTED]",
        ),
        (
            "auth/v1:SHA256Key=SampleMarker",
            "auth/v1:SHA256Key=[REDACTED]",
        ),
        (
            "auth/v1:HTTP2Key=SampleMarker",
            "auth/v1:HTTP2Key=[REDACTED]",
        ),
        (
            "auth: v1:\nc2VjcmV0=",
            "auth: v1:\n[REDACTED]",
        ),
        (
            "auth: v1:\n  c2VjcmV0=",
            "auth: v1:\n  [REDACTED]",
        ),
        (
            "auth: env:\nYWJjZGU=",
            "auth: env:\n[REDACTED]",
        ),
        (
            "auth:\n  v1:\n  c2VjcmV0=",
            "auth:\n  v1:\n  [REDACTED]",
        ),
        (
            "auth: v1:\nc2VjcmV0= CARD_EXPIRED",
            "auth: v1:\n[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1:\nerror_code= CARD_EXPIRED",
            "auth: v1:\nerror_code= CARD_EXPIRED",
        ),
        (
            'auth: oauth2:\n  v1:\n    v2:\n      key="SampleMarker"',
            'auth: oauth2:\n  v1:\n    v2:\n      key="[REDACTED]"',
        ),
        (
            'user_auth/v1: password="SampleMarker"',
            'user_auth/v1: password="[REDACTED]"',
        ),
        (
            'user_auth/v1: password: "SampleMarker"',
            'user_auth/v1: password: "[REDACTED]"',
        ),
        (
            'secret_store:v1:password="SampleMarker"',
            'secret_store:v1:password="[REDACTED]"',
        ),
        (
            'secret_config: password="SampleMarker"',
            'secret_config: password="[REDACTED]"',
        ),
        (
            'user_credentials/v1: password="SampleMarker"',
            'user_credentials/v1: password="[REDACTED]"',
        ),
        (
            'app_secret/v1: password="SampleMarker"',
            'app_secret/v1: password="[REDACTED]"',
        ),
        (
            'db_credentials: password="SampleMarker"',
            'db_credentials: password="[REDACTED]"',
        ),
        (
            "secret_store:v1:error_code=CARD_EXPIRED",
            "secret_store:v1:error_code=CARD_EXPIRED",
        ),
        (
            "user_auth/v1: error_code=CARD_EXPIRED",
            "user_auth/v1: error_code=CARD_EXPIRED",
        ),
        (
            "secret_store:v1: S3CR3T",
            "secret_store:v1: [REDACTED]",
        ),
        (
            "secret_store:v1:S3CR3T",
            "secret_store:[REDACTED]",
        ),
        (
            "api_key: abcdefg= CARD_EXPIRED",
            "api_key: [REDACTED] CARD_EXPIRED",
        ),
        (
            'authentication:\n  "Client_Secret\': "SampleMarker"',
            'authentication:\n  "Client_Secret\': "[REDACTED]"',
        ),
        (
            'auth: oauth2:\n  "Client_Secret\': "SampleMarker"',
            'auth: oauth2:\n  "Client_Secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "Api_Key\': "SampleMarker"',
            'authentication:\n  "Api_Key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "Auth_Token_1\': "SampleMarker"',
            'authentication:\n  "Auth_Token_1\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "myApp.Access_Token\': "SampleMarker"',
            'authentication:\n  "myApp.Access_Token\': "[REDACTED]"',
        ),
        (
            'auth:\n  "OAuthClientSecret\': "SampleMarker"',
            'auth:\n  "OAuthClientSecret\': "[REDACTED]"',
        ),
        (
            'auth:\n  "OAuthToken\': "SampleMarker"',
            'auth:\n  "OAuthToken\': "[REDACTED]"',
        ),
        (
            'auth:\n  "XApiKey\': "SampleMarker"',
            'auth:\n  "XApiKey\': "[REDACTED]"',
        ),
        (
            'auth:\n  "iOSPassword\': "SampleMarker"',
            'auth:\n  "iOSPassword\': "[REDACTED]"',
        ),
        (
            'auth:\n  "authTokenURL\': "SampleMarker"',
            'auth:\n  "authTokenURL\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "X-Api-Key\': "SampleMarker"',
            'authentication:\n  "X-Api-Key\': "[REDACTED]"',
        ),
        (
            (
                "authentication:\n  \"PrimaryServiceAccountClientSecretKey':"
                ' "SampleMarker"'
            ),
            (
                "authentication:\n  \"PrimaryServiceAccountClientSecretKey':"
                ' "[REDACTED]"'
            ),
        ),
        (
            'authentication:\n  "myApp:password\': "SampleMarker"',
            'authentication:\n  "myApp:password\': "[REDACTED]"',
        ),
        (
            'auth:\n  "sub:token\': "SampleMarker"',
            'auth:\n  "sub:token\': "[REDACTED]"',
        ),
        (
            'auth:\n  "oauth2:password\': "SampleMarker"',
            'auth:\n  "oauth2:password\': "[REDACTED]"',
        ),
        (
            'db_credentials:\n  "password\': "SampleMarker"',
            'db_credentials:\n  "password\': "[REDACTED]"',
        ),
        (
            'user_auth:\n  "password\': "SampleMarker"',
            'user_auth:\n  "password\': "[REDACTED]"',
        ),
        (
            'client_secret:\n  "password\': "SampleMarker"',
            'client_secret:\n  "password\': "[REDACTED]"',
        ),
        (
            'secret_config:\n  "password\': "SampleMarker"',
            'secret_config:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth_config:\n  "password\': "SampleMarker"',
            'auth_config:\n  "password\': "[REDACTED]"',
        ),
        (
            'auth:\n"password\': "SampleMarker"',
            'auth:\n"password\': "[REDACTED]"',
        ),
        (
            'authentication:\n"password\': "SampleMarker"',
            'authentication:\n"password\': "[REDACTED]"',
        ),
        (
            'credentials:\n"password\': "SampleMarker"',
            'credentials:\n"password\': "[REDACTED]"',
        ),
        (
            "auth/v1:QWRtaW4= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:SGVsbG8= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:YWJja2U0= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1:\nQWRtaW4= CARD_EXPIRED",
            "auth: v1:\n[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1:\nSGVsbG8= CARD_EXPIRED",
            "auth: v1:\n[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: oauth2:\n  v1:\n    v2:\n      QWRtaW4= CARD_EXPIRED",
            "auth: oauth2:\n  v1:\n    v2:\n      [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:Zm9vYmFy= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:YWJjZGU= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:c2VjcmV0= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:customValURL=SampleMarker",
            "auth/v1:customValURL=[REDACTED]",
        ),
        (
            "auth/v1:tokenURL=SampleMarker",
            "auth/v1:tokenURL=[REDACTED]",
        ),
        (
            "auth/v1:customValA=SampleMarker",
            "auth/v1:customValA=[REDACTED]",
        ),
        (
            "auth/v1:v1KeyA=SampleMarker",
            "auth/v1:v1KeyA=[REDACTED]",
        ),
        (
            "auth/v1:mySixWordCamelKeyVal=SampleMarker",
            "auth/v1:mySixWordCamelKeyVal=[REDACTED]",
        ),
        (
            "auth/v1:iOSPassword= SampleMarker",
            "auth/v1:iOSPassword= [REDACTED]",
        ),
        (
            "db_credentials: v1: env: S3CR3T",
            "db_credentials: v1: env: [REDACTED]",
        ),
        (
            "user_auth: v1: env: S3CR3T",
            "user_auth: v1: env: [REDACTED]",
        ),
        (
            "secret_store: v1: env: S3CR3T",
            "secret_store: v1: env: [REDACTED]",
        ),
        (
            "user_auth: oauth2: S3CR3T",
            "user_auth: oauth2: [REDACTED]",
        ),
        (
            "client_secret: env: S3CR3T",
            "client_secret: env: [REDACTED]",
        ),
        (
            'user_auth/v1: auth: key="SampleMarker"',
            'user_auth/v1: auth: key="[REDACTED]"',
        ),
        (
            'auth:\nenv: "password": "SampleMarker"',
            'auth:\nenv: "password": "[REDACTED]"',
        ),
        (
            'credentials:\nenv: "password": "SampleMarker"',
            'credentials:\nenv: "password": "[REDACTED]"',
        ),
        (
            'secret:\nenv: "password": "SampleMarker"',
            'secret:\nenv: "password": "[REDACTED]"',
        ),
        (
            'auth: env: "password": "SampleMarker"',
            'auth: env: "password": "[REDACTED]"',
        ),
        (
            'auth: v1: "password": "SampleMarker"',
            'auth: v1: "password": "[REDACTED]"',
        ),
        (
            'auth: oauth2: "password": "SampleMarker"',
            'auth: oauth2: "password": "[REDACTED]"',
        ),
        (
            'auth:\n  v1: "password": "SampleMarker"',
            'auth:\n  v1: "password": "[REDACTED]"',
        ),
        (
            'auth:\n  env: "password": "SampleMarker"',
            'auth:\n  env: "password": "[REDACTED]"',
        ),
        (
            'auth:\nuser/v1: "password": "SampleMarker"',
            'auth:\nuser/v1: "password": "[REDACTED]"',
        ),
        (
            'auth:\nmetadata: "password": "SampleMarker"',
            'auth:\nmetadata: "password": "[REDACTED]"',
        ),
        (
            "auth:\n  v1: 'password': 'SampleMarker'",
            "auth:\n  v1: 'password': '[REDACTED]'",
        ),
        (
            'auth:\n  v1: \\"password\\": \\"SampleMarker\\"',
            'auth:\n  v1: \\"password\\": \\"[REDACTED]\\"',
        ),
        (
            'auth: oauth2:\n  v1: "password": "SampleMarker"',
            'auth: oauth2:\n  v1: "password": "[REDACTED]"',
        ),
        (
            'auth: v1: "Client_Secret": "SampleMarker"',
            'auth: v1: "Client_Secret": "[REDACTED]"',
        ),
        (
            'user_auth: v1: "password": "SampleMarker"',
            'user_auth: v1: "password": "[REDACTED]"',
        ),
        (
            'user_auth: env: "password": "SampleMarker"',
            'user_auth: env: "password": "[REDACTED]"',
        ),
        (
            'api_key: v1: "password": "SampleMarker"',
            'api_key: v1: "password": "[REDACTED]"',
        ),
        (
            'auth:\n  v1: "password\': "SampleMarker"',
            'auth:\n  v1: "password\': "[REDACTED]"',
        ),
        (
            'auth:\nenv: "password\': "SampleMarker"',
            'auth:\nenv: "password\': "[REDACTED]"',
        ),
        (
            'auth:\n  env: "Client_Secret\': "SampleMarker"',
            'auth:\n  env: "Client_Secret\': "[REDACTED]"',
        ),
        (
            'auth: v1: "password\': "SampleMarker"',
            'auth: v1: "password\': "[REDACTED]"',
        ),
        (
            'auth: oauth2: "password\': "SampleMarker"',
            'auth: oauth2: "password\': "[REDACTED]"',
        ),
        (
            '"authentication":\n  "password\': "SampleMarker"',
            '"authentication":\n  "password\': "[REDACTED]"',
        ),
        (
            '"authentication":\n  "Api_Key\': "SampleMarker"',
            '"authentication":\n  "Api_Key\': "[REDACTED]"',
        ),
        (
            '"credentials":\n  "password\': "SampleMarker"',
            '"credentials":\n  "password\': "[REDACTED]"',
        ),
        (
            '"token":\n  "password\': "SampleMarker"',
            '"token":\n  "password\': "[REDACTED]"',
        ),
        (
            "'authentication':\n  \"password': \"SampleMarker\"",
            "'authentication':\n  \"password': \"[REDACTED]\"",
        ),
        (
            '{"authentication":\n  "password\': "SampleMarker"}',
            '{"authentication":\n  "password\': "[REDACTED]"}',
        ),
        (
            'authentication:\n  "Api_Key\': "SampleMarker',
            "authentication:\n  \"Api_Key': [REDACTED]",
        ),
        (
            'authentication:\n  "Client_Secret\': "SampleMarker\n',
            "authentication:\n  \"Client_Secret': [REDACTED]",
        ),
        (
            'authentication:\n  "api key\': "SampleMarker"',
            'authentication:\n  "api key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "aws secret key\': "SampleMarker"',
            'authentication:\n  "aws secret key\': "[REDACTED]"',
        ),
        (
            "authentication:\n  \"Api_Key': S3CR3T CARD_EXPIRED",
            "authentication:\n  \"Api_Key': [REDACTED] CARD_EXPIRED",
        ),
        (
            "authentication:\n  \"api key': S3CR3T CARD_EXPIRED",
            "authentication:\n  \"api key': [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:QEdjZjA= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:QEdjZmE= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:ABcdefg= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:ABcdef1= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:JWTAbc1= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:APITok1= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:TLSKey1= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:V1Token= CARD_EXPIRED",
            "auth/v1:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1:\nQEdjZjA= CARD_EXPIRED",
            "auth: v1:\n[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: oauth2:\n  v1:\n    v2:\n      QEdjZjA= CARD_EXPIRED",
            "auth: oauth2:\n  v1:\n    v2:\n      [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth/v1:S3Key=SampleMarker",
            "auth/v1:S3Key=[REDACTED]",
        ),
        (
            "auth/v1:X509Cert=SampleMarker",
            "auth/v1:X509Cert=[REDACTED]",
        ),
        (
            "auth/v1:clientUUID=SampleMarker",
            "auth/v1:clientUUID=[REDACTED]",
        ),
        (
            "auth/v1:SAKey=SampleMarker",
            "auth/v1:SAKey=[REDACTED]",
        ),
        (
            "auth/v1:ADToken=SampleMarker",
            "auth/v1:ADToken=[REDACTED]",
        ),
        (
            "auth/v1:EC2Key=SampleMarker",
            "auth/v1:EC2Key=[REDACTED]",
        ),
        (
            "auth/v1:S3Key = SampleMarker",
            "auth/v1:S3Key = [REDACTED]",
        ),
        (
            'auth/v1:S3Key= "SampleMarker"',
            'auth/v1:S3Key= "[REDACTED]"',
        ),
        (
            "db_credentials: v1: PROD: S3CR3T",
            "db_credentials: v1: PROD: [REDACTED]",
        ),
        (
            "user_auth: v1: Env: S3CR3T",
            "user_auth: v1: Env: [REDACTED]",
        ),
        (
            "user_auth: STAGING: S3CR3T",
            "user_auth: STAGING: [REDACTED]",
        ),
        (
            "user_auth:oauth2: S3CR3T",
            "user_auth:oauth2: [REDACTED]",
        ),
        (
            "signing_key: oauth2: S3CR3T",
            "signing_key: oauth2: [REDACTED]",
        ),
        (
            '{"secret":\n"api_key\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"api_key\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"Secret_Key\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            (
                '{"secret":\n'
                '"aws secret key\': one\ntwo","error_code":"CARD_EXPIRED"}'
            ),
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"Token\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"ApiKey\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"password":\n"password\': one\ntwo","error_code":"CARD_EXPIRED"}',
            '{"password":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            (
                r"{\"secret\":\n"
                r"\"Secret_Key\': one\ntwo\",\"error_code\":\"CARD_EXPIRED\"}"
            ),
            r"{\"secret\":\n\"[REDACTED]\",\"error_code\":\"CARD_EXPIRED\"}",
        ),
        (
            '"authentication":\n  "OAuth_Token\': "SampleMarker"',
            '"authentication":\n  "OAuth_Token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "OAuth_Token\': "SampleMarker"',
            'authentication:\n  "OAuth_Token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "OAuth Token\': "SampleMarker"',
            'authentication:\n  "OAuth Token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "X-Api_Key\': "SampleMarker"',
            'authentication:\n  "X-Api_Key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "x_api key\': "SampleMarker"',
            'authentication:\n  "x_api key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "google cloud secret api key\': "SampleMarker"',
            'authentication:\n  "google cloud secret api key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "Api_Key_v2\': "SampleMarker"',
            'authentication:\n  "Api_Key_v2\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "AUTHORIZATION_Key\': "SampleMarker"',
            'authentication:\n  "AUTHORIZATION_Key\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "Client_Secret_v1\': "SampleMarker"',
            'authentication:\n  "Client_Secret_v1\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "myApp_Secret\': "SampleMarker"',
            'authentication:\n  "myApp_Secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "auth_ClientSecret\': "SampleMarker"',
            'authentication:\n  "auth_ClientSecret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "iOS_Password\': "SampleMarker"',
            'authentication:\n  "iOS_Password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "AWS OAuth Token\': "SampleMarker"',
            'authentication:\n  "AWS OAuth Token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "myClient Secret\': "SampleMarker"',
            'authentication:\n  "myClient Secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "my aws prod api secret key\': "SampleMarker"',
            'authentication:\n  "my aws prod api secret key\': "[REDACTED]"',
        ),
        (
            'auth:\n  "Client_Secret_v1\': "SampleMarker"',
            'auth:\n  "Client_Secret_v1\': "[REDACTED]"',
        ),
        (
            'auth:\nenv: "OAuth_Token\': "SampleMarker"',
            'auth:\nenv: "OAuth_Token\': "[REDACTED]"',
        ),
        (
            "authentication:\n  \"OAuth Token': S3CR3T CARD_EXPIRED",
            "authentication:\n  \"OAuth Token': [REDACTED] CARD_EXPIRED",
        ),
        (
            "authentication:\n  \"X-Api_Key': S3CR3T CARD_EXPIRED",
            "authentication:\n  \"X-Api_Key': [REDACTED] CARD_EXPIRED",
        ),
        (
            "db_credentials: v1: password: S3CR3T",
            "db_credentials: v1: password: [REDACTED]",
        ),
        (
            "user_auth: env: api_key: S3CR3T",
            "user_auth: env: api_key: [REDACTED]",
        ),
        (
            "secret_store: PROD: db_password: S3CR3T",
            "secret_store: PROD: db_password: [REDACTED]",
        ),
        (
            "signing_key: Env: private_key: S3CR3T",
            "signing_key: Env: private_key: [REDACTED]",
        ),
        (
            "db_credentials: password: S3CR3T",
            "db_credentials: password: [REDACTED]",
        ),
        (
            "db_credentials:prod: S3CR3T",
            "db_credentials:prod: [REDACTED]",
        ),
        (
            "user_auth:v1:PROD: S3CR3T",
            "user_auth:v1:PROD: [REDACTED]",
        ),
        (
            "db_credentials: v1: Prod: S3CR3T",
            "db_credentials: v1: Prod: [REDACTED]",
        ),
        (
            "user_auth: Prod: S3CR3T",
            "user_auth: Prod: [REDACTED]",
        ),
        (
            "user_auth: Staging: S3CR3T",
            "user_auth: Staging: [REDACTED]",
        ),
        (
            r"user_auth/v1: password: \"SampleMarker\"",
            r"user_auth/v1: password: \"[REDACTED]\"",
        ),
        (
            "auth: secret:\n  S3CR3T",
            "auth: secret:\n  [REDACTED]",
        ),
        (
            "auth: credentials:\n  YWJjZA==",
            "auth: credentials:\n  [REDACTED]",
        ),
        (
            'auth: secret:\n  "S3CR3T"',
            'auth: secret:\n  "[REDACTED]"',
        ),
        (
            "auth: oauth2: credentials:\npassword: S3CR3T",
            "auth: oauth2: credentials:\npassword: [REDACTED]",
        ),
        (
            "auth: v1: c2VjcmV0= CARD_EXPIRED",
            "auth: v1: [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1: QEdjZjA= CARD_EXPIRED",
            "auth: v1: [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1: YWJjZA==",
            "auth: v1: [REDACTED]",
        ),
        (
            "auth: oauth2: v1: YWJjZA== CARD_EXPIRED",
            "auth: oauth2: v1: [REDACTED] CARD_EXPIRED",
        ),
        (
            r"auth/v1:custom_field= \"SampleMarker\"",
            r"auth/v1:custom_field= \"[REDACTED]\"",
        ),
        (
            r"auth/v1: S3Key= \"SampleMarker two\"",
            r"auth/v1: S3Key= \"[REDACTED]\"",
        ),
        # Spaced colon leaves, next-line leaves, and spaced hops for sensitive
        # heads
        ("db_password: secret123", "db_password: [REDACTED]"),
        ("ssh_passphrase: my_passphrase_123", "ssh_passphrase: [REDACTED]"),
        ("svc_jwt: eyJhbGciOi.payload.sig", "svc_jwt: [REDACTED]"),
        ("db_dsn: postgres://user:secret@host/db", "db_dsn: [REDACTED]"),
        (
            'db_password:\n  {\n    "val": "x"\n  }',
            "db_password:\n  [REDACTED]",
        ),
        ('db_password:\n  "secret123"', 'db_password:\n  "[REDACTED]"'),
        ("db_password:\n  token=x9", "db_password:\n  token=[REDACTED]"),
        ("db_password:\n  YWJjZGVm", "db_password:\n  [REDACTED]"),
        (
            'db_password: password:\n  {\n    "val": "x"\n  }',
            "db_password: password:\n  [REDACTED]",
        ),
        ("auth : db_password: x", "auth : db_password: [REDACTED]"),
        ("service : jwt: token123", "service : jwt: [REDACTED]"),
        ("db : dsn : postgres://u:p@h/db", "db : dsn : [REDACTED]"),
        ("db : db_dsn : S3CR3T", "db : db_dsn : [REDACTED]"),
        ("auth : password : secret", "auth : password : [REDACTED]"),
        ("auth: db_password: x", "auth: db_password: [REDACTED]"),
        ("service: svc_jwt: tok", "service: svc_jwt: [REDACTED]"),
        (
            "db_password: v1: prod: password: S3CR3T",
            "db_password: v1: prod: password: [REDACTED]",
        ),
        (
            "db_password: prod: password: S3CR3T",
            "db_password: prod: password: [REDACTED]",
        ),
        (
            'db_password: v1: password:\n  "secret123"',
            'db_password: v1: password:\n  "[REDACTED]"',
        ),
        (
            "db_password: v1: password:\n  YWJjZGVm",
            "db_password: v1: password:\n  [REDACTED]",
        ),
        (
            "db_password: v1: password:\n  token=x9",
            "db_password: v1: password:\n  token=[REDACTED]",
        ),
        # Underscore and PascalCase_lowercase mismatched-quote headers
        (
            '{"auth":\n  "_password\': S3CR3T\n}',
            '{"auth":\n  "_password\': [REDACTED]\n}',
        ),
        (
            '{"auth":\n  "password_\': S3CR3T\n}',
            '{"auth":\n  "password_\': [REDACTED]\n}',
        ),
        (
            '{"auth":\n  "__password\': S3CR3T\n}',
            '{"auth":\n  "__password\': [REDACTED]\n}',
        ),
        (
            '{"auth":\n  "Bearer_token\': S3CR3T\n}',
            '{"auth":\n  "Bearer_token\': [REDACTED]\n}',
        ),
        (
            '{"auth":\n  "Access_secret\': S3CR3T\n}',
            '{"auth":\n  "Access_secret\': [REDACTED]\n}',
        ),
        (
            r'{"auth":\n  \"_password\': S3CR3T\n}',
            r'{"auth":\n  \"_password\': [REDACTED]\n}',
        ),
        (
            r'{"auth":\n  \"Bearer_token\': S3CR3T\n}',
            r'{"auth":\n  \"Bearer_token\': [REDACTED]\n}',
        ),
        (
            'authentication:\n  "ApiKey_secret\': "SampleMarker"',
            'authentication:\n  "ApiKey_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "AccessKey_secret\': "SampleMarker"',
            'authentication:\n  "AccessKey_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "ClientSecret_token\': "SampleMarker"',
            'authentication:\n  "ClientSecret_token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "RefreshToken_secret\': "SampleMarker"',
            'authentication:\n  "RefreshToken_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "UserAuth_token\': "SampleMarker"',
            'authentication:\n  "UserAuth_token\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "BigQuery_secret\': "SampleMarker"',
            'authentication:\n  "BigQuery_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "AccessToken_secret\': "SampleMarker"',
            'authentication:\n  "AccessToken_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "ServiceAccount_password\': "SampleMarker"',
            'authentication:\n  "ServiceAccount_password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "ClientSecret_hash\': "SampleMarker"',
            'authentication:\n  "ClientSecret_hash\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "OAuthClient_secret\': "SampleMarker"',
            'authentication:\n  "OAuthClient_secret\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "FirebaseAuth_token\': "SampleMarker"',
            'authentication:\n  "FirebaseAuth_token\': "[REDACTED]"',
        ),
        # Multiline JSON string lookalikes (pre- and post-budget) and child KV
        # members
        (
            '{"secret":\n"password\': \'one\'\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': (one)\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': {a:1}\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': [1]\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': \\"one\\"\ntwo","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"password\': \'one\'\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"password\': (one)\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"password\': {a:1}\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"password\': [1]\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"ok":1} ' * 32
            + '{"secret":\n"password\': \\"one\\"\ntwo","error_code":"CARD_EXPIRED"}',
            '{"ok":1} ' * 32
            + '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"authentication":\n  "password\': S3CR3T\n}',
            '{"authentication":\n  "password\': [REDACTED]\n}',
        ),
        (
            '{"authentication":\n  "password\': S3CR3T, "error_code": "CARD_EXPIRED"}',
            '{"authentication":\n  "password\': [REDACTED], "error_code": "CARD_EXPIRED"}',
        ),
        (
            '{"authentication":\n  "password\': S3CR3T}, "error_code": "CARD_EXPIRED"}',
            '{"authentication":\n  "password\': [REDACTED]}, "error_code": "CARD_EXPIRED"}',
        ),
        (
            '{"authentication":\n  \\"password\': S3CR3T, \\"error_code\\": \\"CARD_EXPIRED\\"}',
            '{"authentication":\n  \\"password\': [REDACTED], \\"error_code\\": \\"CARD_EXPIRED\\"}',
        ),
        (
            '{"authentication":\n  \\"password\': S3CR3T, "error_code": "CARD_EXPIRED"}',
            '{"authentication":\n  \\"password\': [REDACTED], "error_code": "CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': one, two",\n"error_code": "CARD_EXPIRED"}',
            '{"secret":"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': one,",\n"error_code": "CARD_EXPIRED"}',
            '{"secret":"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        # Quoted mismatched-quote guards, JSON enclosures, and colon chains
        (
            '{\n  "authentication":\n  "password\': "two"\n}',
            '{\n  "authentication":\n  "password\': "[REDACTED]"\n}',
        ),
        (
            'authentication:\n  "password\': "one"',
            'authentication:\n  "password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "password\': "SK_LIVE_SECRET_999',
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            'authentication:\n  "password\': "MY_PROD_TOKEN',
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            'authentication:\n  "secret\': "AWS_SECRET_999\nCARD_EXPIRED',
            "authentication:\n  \"secret': [REDACTED]\nCARD_EXPIRED",
        ),
        (
            'authentication:\n  "password\': "CLIENT_SECRET_V2\nmore',
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            'authentication:\n  "password\': "ONE_APP_SECRET',
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            'authentication:\n  "password\': " S3CR3T"',
            'authentication:\n  "password\': "[REDACTED]"',
        ),
        (
            'password:\n"password\': " S3CR3T"',
            'password:\n"password\': "[REDACTED]"',
        ),
        (
            'authentication:\n  "password\': " S3CR3T',
            "authentication:\n  \"password': [REDACTED]",
        ),
        (
            'authentication:\n  "password\': S3CR3T CARD_EXPIRED"',
            'authentication:\n  "password\': [REDACTED] CARD_EXPIRED"',
        ),
        (
            r"authentication:\n  \"password\': S3CR3T CARD_EXPIRED\"",
            r"authentication:\n  \"password\': [REDACTED] CARD_EXPIRED\"",
        ),
        (
            '{"password":\n"SampleMarker_password\': one"}',
            '{"password":"[REDACTED]"}',
        ),
        (
            '{\n  "authentication":\n  "password\': "S3CR3T"\n  done"\n}',
            '{\n  "authentication":\n  "[REDACTED]"\n}',
        ),
        (
            r"{\n  \"authentication\":\n  \"password\': \"S3CR3T\"\n  done\"\n}",
            r"{\n  \"authentication\":\n  \"[REDACTED]\"\n}",
        ),
        (
            '{"secret":\n"password\': "alpha" beta\ngamma","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': first, second\nthird","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': (a), b\nc","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            "{}\n" * 33
            + '{"password":\n"SampleMarker_password\': one, two\nthree"}',
            "{}\n" * 33 + '{"password":\n"[REDACTED]"}',
        ),
        (
            "{}\n" * 33
            + r"{\"password\":\n\"SampleMarker_password\': \"alpha\", two\"}",
            "{}\n" * 33 + r"{\"password\":\n\"[REDACTED]\"}",
        ),
        (
            r"{\"password\":"
            + "\n"
            + r"\"SampleMarker_password\': one\ntwo\",\"error_code\":\"CARD_EXPIRED\"}",
            r"{\"password\":"
            + "\n"
            + r"\"[REDACTED]\",\"error_code\":\"CARD_EXPIRED\"}",
        ),
        (
            '{"secret":\n\'password": alpha\nbeta\', "error_code": "CARD_EXPIRED"}',
            '{"secret":\n\'[REDACTED]\', "error_code": "CARD_EXPIRED"}',
        ),
        (
            r'{\"secret\":\n\'password": alpha\\nbeta\',\"error_code\":\"CARD_EXPIRED\"}',
            r"{\"secret\":\n\'[REDACTED]\',\"error_code\":\"CARD_EXPIRED\"}",
        ),
        (
            r'{\"secret\":\n\\\'password": alpha\nbeta\\\',\"error_code\":\"CARD_EXPIRED\"}',
            r"{\"secret\":\n\\\'[REDACTED]\\\',\"error_code\":\"CARD_EXPIRED\"}",
        ),
        (
            '{"secret":\n"password\': '
            + "x" * 2100
            + '\ntail","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': '
            + "x" * 10000
            + '\ntail","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            "password: Hunter: FAILED",
            "password: [REDACTED] FAILED",
        ),
        (
            "password: Timeout: expired",
            "password: [REDACTED] expired",
        ),
        (
            "password: Admin: error occurred",
            "password: [REDACTED] error occurred",
        ),
        (
            "db_password: Hunter: FAILED",
            "db_password: [REDACTED] FAILED",
        ),
        (
            "signing_key: Env:\n  private_key: S3CR3T",
            "signing_key: Env:\n  private_key: [REDACTED]",
        ),
        (
            "secret_store: PROD:\n  db_password: S3CR3T",
            "secret_store: PROD:\n  db_password: [REDACTED]",
        ),
        (
            "user_auth: status: ok",
            "user_auth: status: ok",
        ),
        (
            "credentials: auth_error: CARD_EXPIRED",
            "credentials: auth_error: CARD_EXPIRED",
        ),
        (
            'db_password: v1:\n"S3CR3T"',
            'db_password: v1:\n"[REDACTED]"',
        ),
        (
            'db_credentials: prod:\n"S3CR3T"',
            'db_credentials: prod:\n"[REDACTED]"',
        ),
        (
            "db_password: v1:\nCARD_EXPIRED",
            "db_password: [REDACTED]\nCARD_EXPIRED",
        ),
        (
            "db_password:v1:password: S3CR3T",
            "db_password:v1:password: [REDACTED]",
        ),
        (
            "db_password:v1:password:\n  S3CR3T",
            "db_password:v1:password:\n  [REDACTED]",
        ),
        (
            "db_credentials:password:\n  S3CR3T",
            "db_credentials:password:\n  [REDACTED]",
        ),
        (
            'db_password:password:\n"S3CR3T"',
            'db_password:password:\n"[REDACTED]"',
        ),
        (
            'db_credentials:Tenant:password="S3CR3T, PART2"',
            'db_credentials:Tenant:password="[REDACTED]"',
        ),
        (
            'db_password:tenant:password="S3CR3T, PART2"',
            'db_password:tenant:password="[REDACTED]"',
        ),
    ):
      with self.subTest(container_colon_and_url_host=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

  def test_pem_multiline_json_member_bounds_and_colon_status_guards(
      self,
  ) -> None:
    from analytics.trajectory_extractor import _extract_error_markers  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first
    from analytics.trajectory_extractor import scrub_sensitive_text

    for sample, expected in (
        (
            'token: "-----BEGIN PRIVATE KEY-----\n'
            "MIIF_SECRET_PART2\n"
            "CARD_EXPIRED",
            "token: [REDACTED]",
        ),
        (
            'private_key="-----BEGIN RSA PRIVATE KEY-----\n'
            "MIIF_SECRET_2\n"
            "CARD_EXPIRED",
            "private_key=[REDACTED]",
        ),
        (
            "password: '-----BEGIN EC PRIVATE KEY-----\n"
            "SECRET_LINE\n"
            "CARD_EXPIRED",
            "password: [REDACTED]",
        ),
        (
            'password="S3CR3T\nCARD_EXPIRED\nMORE_SECRET',
            "password=[REDACTED]",
        ),
        (
            'api_key="S3CR3T\nCARD_EXPIRED\nMORE_KEY_BYTES',
            "api_key=[REDACTED]",
        ),
        (
            'secret="S3CR3T\nCARD_EXPIRED\nSECRET_LINE3_UNPROTECTED',
            "secret=[REDACTED]",
        ),
        (
            r"\"password\": \"S3CR3T\nCARD_EXPIRED",
            r"\"password\": [REDACTED]\nCARD_EXPIRED",
        ),
        (
            r"password: \'S3CR3T\nCARD_EXPIRED",
            r"password: [REDACTED]\nCARD_EXPIRED",
        ),
        (
            r"\"token\": \"S3CR3T\nDEADLINE_EXCEEDED",
            r"\"token\": [REDACTED]\nDEADLINE_EXCEEDED",
        ),
        (
            r'{"log": "\"password\": \"S3CR3T\\nCARD_EXPIRED"}',
            r'{"log":"\"password\": [REDACTED]\\nCARD_EXPIRED"}',
        ),
        (
            '{"password": "S3CR3T" oops} '
            '{"error_code": "CARD_EXPIRED", "token": "TOK"}',
            '{"password": "[REDACTED]" oops} '
            '{"error_code":"CARD_EXPIRED","token":"[REDACTED]"}',
        ),
        (
            '{"password": "S3CR3T" oops] '
            '{"error_code": "CARD_EXPIRED", "token": "TOK"}',
            '{"password": "[REDACTED]" oops] '
            '{"error_code":"CARD_EXPIRED","token":"[REDACTED]"}',
        ),
        (
            '{"password": "S3CR3T" CARD_EXPIRED} {"ok": "1"}',
            '{"password": "[REDACTED]" CARD_EXPIRED} {"ok": "1"}',
        ),
        (
            '{"password": "S3CR3T   "   , "error": "CARD_EXPIRED"}',
            '{"password":"[REDACTED]","error":"CARD_EXPIRED"}',
        ),
        (
            r"{\"password\": \"S3CR3T\" oops\n}\n"
            r"{\"error_code\": \"CARD_EXPIRED\", \"token\": \"TOK\"}",
            r"{\"password\": \"[REDACTED]\" oops\n}\n"
            r"{\"error_code\": \"CARD_EXPIRED\", \"token\": \"[REDACTED]\"}",
        ),
        (
            '{\n  "secret":\n'
            '  "SampleMarker_password\': one, "CARD_EXPIRED"\n}',
            '{\n  "secret":\n  "[REDACTED]"CARD_EXPIRED"\n}',
        ),
        (
            '{\n  "secret":\n'
            '  "SampleMarker_password\': one" "CARD_EXPIRED"\n}',
            '{\n  "secret":\n  "[REDACTED]" "CARD_EXPIRED"\n}',
        ),
        (
            '{"secret":\n"password\': "alpha"\n} beta",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n\\\'password": alpha\nbeta\','
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n[REDACTED],"error_code":"CARD_EXPIRED"}',
        ),
        (
            '{\n  "authentication":\n  "password\': "S3CR3T"\n  }\n',
            '{\n  "authentication":\n  "password\': "[REDACTED]"\n  }\n',
        ),
        (
            "{\n  'authentication':\n  'password\": 'S3CR3T'\n  }\n",
            "{\n  'authentication':\n" "  'password\": '[REDACTED]'\n  }\n",
        ),
        (
            '{\n  "authentication":\n  "password\': "S3CR3T"\n'
            '  "error_code": "CARD_EXPIRED"\n}',
            '{\n  "authentication":\n  "password\': "[REDACTED]"\n'
            '  "error_code": "CARD_EXPIRED"\n}',
        ),
        (
            r"{\n  \"authentication\":\n" r"  \"password\': \"S3CR3T\"\n  }\n",
            r"{\n  \"authentication\":\n"
            r"  \"password\': \"[REDACTED]\"\n  }\n",
        ),
        (
            r"{\n  \"authentication\":\n  \"password\': \"S3CR3T\"\n"
            r"  \"error_code\": \"CARD_EXPIRED\"\n}",
            r"{\n  \"authentication\":\n  \"password\': \"[REDACTED]\"\n"
            r"  \"error_code\": \"CARD_EXPIRED\"\n}",
        ),
        (
            '{\n  "authentication":\n  "password\': "S3CR3T",\n  } beta"\n}',
            '{\n  "authentication":\n  "[REDACTED]"\n}',
        ),
        (
            r"{\n  \"authentication\":\n"
            r"  \"password\': \"S3CR3T\",\n  } beta\"\n}",
            r"{\n  \"authentication\":\n  \"[REDACTED]\"\n}",
        ),
        (
            '{"a": "prefix \'password\': \\"S3CR3T\\"\\n'
            '  \\"next\\": \\"OK\\"", '
            '"secret": "password\': \\"TOK\\"\\n  hello"}',
            '{"a":"prefix \'password\': \\"[REDACTED]\\"\\n'
            '  \\"next\\": \\"OK\\"","secret":"[REDACTED]"}',
        ),
        (
            "db_password: Env: CARD_EXPIRED",
            "db_password: [REDACTED] CARD_EXPIRED",
        ),
        (
            "db_password: PROD: CARD_EXPIRED",
            "db_password: [REDACTED] CARD_EXPIRED",
        ),
        (
            "token: Env: CARD_EXPIRED",
            "token: [REDACTED] CARD_EXPIRED",
        ),
        (
            "token: PROD: CARD_EXPIRED",
            "token: [REDACTED] CARD_EXPIRED",
        ),
        (
            "api_key: v2: CARD_EXPIRED",
            "api_key: [REDACTED] CARD_EXPIRED",
        ),
        (
            "password: Status: CARD_EXPIRED",
            "password: [REDACTED] CARD_EXPIRED",
        ),
        (
            "password: reason: CARD_EXPIRED",
            "password: [REDACTED] CARD_EXPIRED",
        ),
        (
            "user_auth: status: CARD_EXPIRED",
            "user_auth: [REDACTED] CARD_EXPIRED",
        ),
        (
            "credentials: Auth: CARD_EXPIRED",
            "credentials: [REDACTED] CARD_EXPIRED",
        ),
        (
            "auth: v1: CARD_EXPIRED",
            "auth: [REDACTED] CARD_EXPIRED",
        ),
        (
            "secret_store: Env: CARD_EXPIRED",
            "secret_store: [REDACTED] CARD_EXPIRED",
        ),
        (
            "password: Secret: status: ok",
            "password: [REDACTED] status: ok",
        ),
        (
            "password: secret: status: ok",
            "password: [REDACTED] status: ok",
        ),
        (
            "password: my secret hunter2 CARD_EXPIRED",
            "password: [REDACTED] secret hunter2 CARD_EXPIRED",
        ),
        (
            "token: John: Doe: CARD_EXPIRED",
            "token: [REDACTED] Doe: CARD_EXPIRED",
        ),
        (
            "db_password: v1: password: S3CR3T",
            "db_password: v1: password: [REDACTED]",
        ),
        (
            "secret_store: password: S3CR3T",
            "secret_store: password: [REDACTED]",
        ),
        (
            "oauth: reason: expired",
            "oauth: reason: expired",
        ),
    ):
      with self.subTest(sample=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    self.assertEqual(
        _extract_error_markers(r"\"password\": \"S3CR3T\nCARD_EXPIRED"),
        ["CARD_EXPIRED"],
    )
    self.assertEqual(
        _extract_error_markers(r"password: \'S3CR3T\nCARD_EXPIRED"),
        ["CARD_EXPIRED"],
    )

    for s3_label, s3_payload in (
        (
            "brace_member_bound",
            '{"password": "S3CR3T" oops} '
            '{"error_code": "CARD_EXPIRED", "token": "TOK"}',
        ),
        (
            "bracket_member_bound",
            '{"password": "S3CR3T" oops] '
            '{"error_code": "CARD_EXPIRED", "token": "TOK"}',
        ),
        (
            "trailing_space_member_bound",
            '{"password": "S3CR3T   "   , "error": "CARD_EXPIRED"}',
        ),
        (
            "escaped_brace_member_bound",
            r"{\"password\": \"S3CR3T\" oops\n}\n"
            r"{\"error_code\": \"CARD_EXPIRED\", \"token\": \"TOK\"}",
        ),
    ):
      with self.subTest(s3_member_bound=s3_label):
        s3_out = extract_s3_outcome_first(
            {
                "turns": [
                    {
                        "turn_index": 0,
                        "turn_id": f"inv_{s3_label}",
                        "events": [
                            {
                                "author": "customer_ops_agent",
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": s3_payload}],
                                },
                            }
                        ],
                    }
                ]
            },
            metrics={"error_summary": s3_payload},
        )
        self.assertIn("has_error=True", s3_out)
        self.assertIn("CARD_EXPIRED", s3_out)
        self.assertIn("[REDACTED]", s3_out)
        self.assertNotIn("S3CR3T", s3_out)
        self.assertNotIn("TOK", s3_out)

  def test_p1_json_bounds_error_parity_colon_eq_chains_and_url_amp(
      self,
  ) -> None:
    from analytics.trajectory_extractor import _extract_error_markers  # noqa: PLC0415
    from analytics.trajectory_extractor import extract_s3_outcome_first
    from analytics.trajectory_extractor import scrub_sensitive_text

    for sample, expected in (
        (
            '{"password": "S3CR3T" oops} token: TOK "tail"',
            '{"password": "[REDACTED]" oops} token: [REDACTED] "tail"',
        ),
        (
            'password: "SECRET_1\nCARD_EXPIRED secret_token_on_same_line',
            "password: [REDACTED]",
        ),
        (
            'password="line1\nCARD_EXPIRED S3CR3T_TAIL',
            "password=[REDACTED]",
        ),
        (
            r"password=\"line1\nCARD_EXPIRED S3CR3T_TAIL",
            "password=[REDACTED]",
        ),
        (
            'password: "line1\nERROR: CARD_EXPIRED S3CR3T_TAIL',
            "password: [REDACTED]",
        ),
        (
            'password="line1\nS3CR3T_HEAD CARD_EXPIRED',
            "password=[REDACTED]",
        ),
        (
            r"password=\"line1\nS3CR3T_HEAD CARD_EXPIRED",
            "password=[REDACTED]",
        ),
        (
            'password="line1\nTOKEN_LEAK ERROR: CARD_EXPIRED',
            "password=[REDACTED]",
        ),
        (
            'password="S3CR3T_LINE1\nS3CR3T_LINE2 CARD_EXPIRED',
            "password=[REDACTED]",
        ),
        (
            r"\"password\": \"S3CR3T_1\nS3CR3T_2 CARD_EXPIRED",
            r"\"password\": [REDACTED]",
        ),
        (
            r'password="line1\nS3CR3T_LINE2\\nCARD_EXPIRED',
            "password=[REDACTED]",
        ),
        (
            r"\"password\": \"S3CR3T_LINE1\nS3CR3T_LINE2\\nCARD_EXPIRED",
            r"\"password\": [REDACTED]",
        ),
        (
            'password="line1\nERROR: CARD_EXPIRED',
            "password=[REDACTED]\nERROR: CARD_EXPIRED",
        ),
        (
            '{"secret":\n"password\': alpha,\n} beta",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"password":\n"SampleMarker_password\': one,\n} beta"}',
            '{"password":\n"[REDACTED]"}',
        ),
        (
            '{"secret":\n"password\': alpha,\n} S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': alpha,\n] S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': alpha\n, S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': alpha, } S3CR3T_BETA\n",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"password\': alpha ] S3CR3T_BETA\n",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"bad\n, "secret":\n\\"password\': alpha, } S3CR3T_BETA\n\\",'
            ' "error":"CARD_EXPIRED"}',
            '{"bad\n, "secret":\n\\"[REDACTED]\\", "error":"CARD_EXPIRED"}',
        ),
        (
            '{"bad\n, "secret":\n\\"password\': alpha,\n} S3CR3T_BETA\\",'
            ' "error":"CARD_EXPIRED"}',
            '{"bad\n, "secret":\n\\"[REDACTED]\\", "error":"CARD_EXPIRED"}',
        ),
        (
            '{"bad\n, "secret":\n\\"password\': alpha\n, S3CR3T_BETA\\",'
            ' "error":"CARD_EXPIRED"}',
            '{"bad\n, "secret":\n\\"[REDACTED]\\", "error":"CARD_EXPIRED"}',
        ),
        (
            "credentials: hunter2: status: ok",
            "credentials: [REDACTED] status: ok",
        ),
        (
            "secret: hunter2: status: ok",
            "secret: [REDACTED] status: ok",
        ),
        (
            "credentials: mypass: reason: failed",
            "credentials: [REDACTED] reason: failed",
        ),
        (
            "oauth: hunter2: result: ok",
            "oauth: [REDACTED] result: ok",
        ),
        (
            "credentials: hunter2: S3CR3T",
            "credentials: [REDACTED] S3CR3T",
        ),
        (
            "secret: hunter2: S3CR3T",
            "secret: [REDACTED] S3CR3T",
        ),
        (
            "credentials: hunter2: password: S3CR3T",
            "credentials: [REDACTED] password: [REDACTED]",
        ),
        (
            "secret: hunter2: Token: S3CR3T",
            "secret: [REDACTED] Token: [REDACTED]",
        ),
        (
            "credentials: v1/hunter2: status: ok",
            "credentials: [REDACTED] status: ok",
        ),
        (
            "auth: prod/v1: password: S3CR3T",
            "auth: prod/v1: password: [REDACTED]",
        ),
        (
            "auth: v1: password: S3CR3T",
            "auth: v1: password: [REDACTED]",
        ),
        (
            "auth: credentials:\n  c2VjcmV0= CARD_EXPIRED",
            "auth: credentials:\n  [REDACTED] CARD_EXPIRED",
        ),
        (
            "credentials: env: password: S3CR3T",
            "credentials: env: password: [REDACTED]",
        ),
        (
            'auth:Tenant:password="SampleMarker"',
            'auth:Tenant:password="[REDACTED]"',
        ),
        (
            'auth:myService:password="SampleMarker"',
            'auth:myService:password="[REDACTED]"',
        ),
        (
            'authentication:\n  auth:myService:password="SampleMarker"',
            'authentication:\n  auth:myService:password="[REDACTED]"',
        ),
        (
            'auth:customer_identity_service:password="SampleMarker"',
            'auth:customer_identity_service:password="[REDACTED]"',
        ),
        (
            'auth:myService:password={"v":"SampleMarker"}',
            "auth:myService:password=[REDACTED]",
        ),
        (
            'db_password:myService:password="SampleMarker"',
            'db_password:myService:password="[REDACTED]"',
        ),
        (
            'user_auth:MyService:password="SampleMarker"',
            'user_auth:MyService:password="[REDACTED]"',
        ),
        (
            'secret:secret="SampleMarker"',
            'secret:secret="[REDACTED]"',
        ),
        (
            'auth:auth="SampleMarker"',
            'auth:auth="[REDACTED]"',
        ),
        (
            'auth:v1:v1="SampleMarker"',
            'auth:v1:v1="[REDACTED]"',
        ),
        (
            "auth:oauth2:credentials:secret:"
            'authorization:password="SampleMarker"',
            "auth:oauth2:credentials:secret:"
            'authorization:password="[REDACTED]"',
        ),
        (
            "http://localhost:1234&SampleMarker@example.test",
            "http://localhost:[REDACTED]@example.test",
        ),
        (
            "https://10.0.0.1:443&SampleMarker@example.test",
            "https://10.0.0.1:[REDACTED]@example.test",
        ),
        (
            '{"password": "val" {"a": "b"} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "val" ["b"] S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            r'{"password": \"val\" {\"a\": \"b\"} S3CR3T\", \"other\": 1}',
            r'{"password": \"[REDACTED]\", \"other\": 1}',
        ),
        (
            '{"password": "val" {"a": "b"} S3CR3T\n", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"secret":\n"SampleMarker_password\': "alpha" } S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"SampleMarker_password\': "alpha" ] S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            r'{"bad\n, "secret":\n\"SampleMarker_password\': '
            r'\"alpha\" } S3CR3T_BETA\", "error":"CARD_EXPIRED"}',
            r'{"bad\n, "secret":\n\"[REDACTED]\", "error":"CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"SampleMarker_password\': "alpha" } S3CR3T_BETA",'
            '"next":"ok"}',
            '{"secret":\n"[REDACTED]","next":"ok"}',
        ),
        (
            r'{"bad\n, "secret":\n\"SampleMarker_password\': '
            r'\"alpha\" } S3CR3T_BETA\", "next":"ok"}',
            r'{"bad\n, "secret":\n\"[REDACTED]\", "next":"ok"}',
        ),
        (
            '{"secret": "SampleMarker_password\': "alpha" } S3CR3T_BETA"}',
            '{"secret": "[REDACTED]"}',
        ),
        (
            '{"password": "alpha"} log "hi", "u":"a"',
            '{"password":"[REDACTED]"} log "hi", "u":"a"',
        ),
        (
            '{"a": \'bad\', "password": "alpha"} log "hi", "u":"a"',
            '{"a": \'bad\', "password": "[REDACTED]"} log "hi", "u":"a"',
        ),
        (
            '{"password": "alpha"} S3CR3T_BETA',
            '{"password":"[REDACTED]"} S3CR3T_BETA',
        ),
        (
            "secrets:hunter2: extra",
            "secrets:[REDACTED] extra",
        ),
        (
            "credentials:hunter2:foo: bar",
            "credentials:[REDACTED] bar",
        ),
        (
            "auth:hunter2:error: fail",
            "auth:[REDACTED] fail",
        ),
        (
            "password:hunter2:region=us-east-1",
            "password:[REDACTED]",
        ),
        (
            "auth:hunter2:region=us-east-1",
            "auth:[REDACTED]",
        ),
        (
            "password:hunter2:auth_error: CARD_EXPIRED",
            "password:[REDACTED] CARD_EXPIRED",
        ),
        (
            "auth:hunter2:auth_error: CARD_EXPIRED",
            "auth:[REDACTED] CARD_EXPIRED",
        ),
        (
            "credentials:hunter2: foo=bar",
            "credentials:[REDACTED] foo=bar",
        ),
        (
            "password:hunter2: foo=bar",
            "password:[REDACTED] foo=bar",
        ),
        (
            "auth:hunter2:status: ok",
            "auth:[REDACTED] ok",
        ),
        (
            "auth:v1:hunter2:status: ok",
            "auth:[REDACTED] ok",
        ),
        (
            "auth:hunter2:token_count: 5",
            "auth:[REDACTED] 5",
        ),
        (
            "auth/hunter2: status: ok",
            "auth/hunter2: [REDACTED] ok",
        ),
        (
            "auth/hunter2:token_count: 5",
            "auth/hunter2:[REDACTED] 5",
        ),
        (
            "password:foo:bar=S3CR3T",
            "password:foo:bar=[REDACTED]",
        ),
        (
            "auth: v1/v2: status: ok",
            "auth: v1/v2: status: ok",
        ),
        (
            "auth:v1:token_count: 5",
            "auth:v1:token_count: 5",
        ),
        (
            'auth:myService/password="SampleMarker"',
            'auth:myService/password="[REDACTED]"',
        ),
        (
            'auth:myService.password="SampleMarker"',
            'auth:myService.password="[REDACTED]"',
        ),
        (
            'auth:_Password="SampleMarker"',
            'auth:_Password="[REDACTED]"',
        ),
        (
            'auth:v1/myService:password="SampleMarker"',
            'auth:v1/myService:password="[REDACTED]"',
        ),
        (
            'auth:Tenant/v1:password="SampleMarker"',
            'auth:Tenant/v1:password="[REDACTED]"',
        ),
        (
            'auth:myService.prod:password="SampleMarker"',
            'auth:myService.prod:password="[REDACTED]"',
        ),
        (
            'auth:v1.Tenant:password="SampleMarker"',
            'auth:v1.Tenant:password="[REDACTED]"',
        ),
        (
            'auth:v1/custom_field="SampleMarker"',
            'auth:v1/custom_field="[REDACTED]"',
        ),
        (
            'authentication:\n  v1/key="SampleMarker"',
            'authentication:\n  v1/key="[REDACTED]"',
        ),
        (
            'credentials:v1/key="SampleMarker"',
            'credentials:v1/key="[REDACTED]"',
        ),
        (
            'credentials:\n  v1/key="SampleMarker"',
            'credentials:\n  v1/key="[REDACTED]"',
        ),
        (
            'token:\n  v1/key="SampleMarker"',
            'token:\n  v1/key="[REDACTED]"',
        ),
        (
            "endpoint: https://example.com/a=1?b=2",
            "endpoint: https://example.com/a=1?b=2",
        ),
        (
            "path: /usr/local/bin=ignored",
            "path: /usr/local/bin=ignored",
        ),
        (
            "auth: status=ok",
            "auth: status=ok",
        ),
        (
            "auth:status=ok",
            "auth:status=ok",
        ),
        (
            "auth:https://example.com/callback?code=public",
            "auth:[REDACTED]",
        ),
    ):
      with self.subTest(sample=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    self.assertEqual(_extract_error_markers(r"foo\\nCARD_EXPIRED"), [])

    s3_colon_payload = "credentials: hunter2: status: ok"
    s3_out = extract_s3_outcome_first(
        {
            "turns": [
                {
                    "turn_index": 0,
                    "turn_id": "inv_colon_chain",
                    "events": [
                        {
                            "author": "customer_ops_agent",
                            "content": {
                                "role": "model",
                                "parts": [{"text": s3_colon_payload}],
                            },
                        }
                    ],
                }
            ]
        },
        metrics={"error_summary": s3_colon_payload},
    )
    self.assertIn("has_error=True", s3_out)
    self.assertIn("credentials=[REDACTED]", s3_out)
    self.assertIn("status=ok", s3_out)
    self.assertNotIn("hunter2", s3_out)

    for perf_label, perf_payload, expected_tail in (
        (
            "malformed_json_repeated",
            '{"password": "x" a '
            + " ".join('{"password": "x" a' for _ in range(1600))
            + ', "z": 1}',
            '"z"',
        ),
        (
            "malformed_json_braces_newlines",
            "{\n"
            + " ".join('{"password": "x" {} a' for _ in range(1600))
            + ',\n"z": 1}',
            '"z"',
        ),
        (
            "escaped_log_repeated",
            '{"log": "'
            + " ".join(r"{\"password\": \"x\" a" for _ in range(1600))
            + r", \"z\": 1}",
            r"\"z\"",
        ),
        (
            "escaped_member_repeated",
            r"{\"password\": \"x\" a "
            + " ".join(r"{\"password\": \"x\" a" for _ in range(1600))
            + r", \"z\": 1}",
            r"\"z\"",
        ),
        (
            "escaped_braces_repeated",
            r"{\"password\": \"x\" {} " * 1600 + r", \"z\": 1}",
            r"\"z\"",
        ),
    ):
      with self.subTest(perf_shape=perf_label):
        out, elapsed = _timed_scrub_median_sec(
            scrub_sensitive_text, perf_payload
        )
        self.assertLess(elapsed, 5.0, f"{perf_label} took {elapsed:.3f}s")
        self.assertIn("[REDACTED]", out)
        self.assertIn(expected_tail, out)

    escaped_secret_tail = (
        r"{ \"secret\":\n\"SampleMarker_password\': \"alpha\" "
        + ("b" * 6500)
        + r" S3CR3T_BETA\"}"
    )
    for boundary_label, payload, forbidden_tokens, required_tokens in (
        (
            "boundary_secret_after_prefix",
            '{"password": "x" oops '
            + ("a" * 9974)
            + ' { "secret":\n"SampleMarker_password\': "alpha" '
            + ("b" * 6500)
            + ' S3CR3T_BETA"}',
            ("alpha", "S3CR3T_BETA", "bbbbbb"),
            ("[REDACTED]",),
        ),
        (
            "boundary_password_after_prefix",
            '{"password": "x" oops '
            + ("a" * 9974)
            + ' {"password": "alpha" '
            + ("b" * 6500)
            + ' S3CR3T_BETA"}',
            ("alpha", "S3CR3T_BETA", "bbbbbb"),
            ("[REDACTED]",),
        ),
        (
            "boundary_escaped_with_leading_key",
            r"{\"k\":1, \"password\": \"x\" oops "
            + ("a" * 9974)
            + " "
            + escaped_secret_tail,
            ("alpha", "S3CR3T_BETA", "bbbbbb"),
            ("[REDACTED]",),
        ),
        (
            "boundary_escaped_password_prefix",
            r"{\"password\": \"x\" oops "
            + ("a" * 9974)
            + " "
            + escaped_secret_tail,
            ("alpha", "S3CR3T_BETA", "bbbbbb"),
            ("[REDACTED]",),
        ),
        (
            "boundary_16365_second_password",
            '{"password": "a" ' + ("x" * 16365) + ' {"password": "b" S3CR3T"}}',
            ("S3CR3T",),
            ("[REDACTED]",),
        ),
        (
            "boundary_16400_second_password",
            '{"password": "a" ' + ("x" * 16400) + ' {"password": "b" S3CR3T"}}',
            ("S3CR3T",),
            ("[REDACTED]",),
        ),
        (
            "boundary_16250_multiline_value",
            '{"secret": "first" '
            + ("a" * 16250)
            + '{"password": "x" "y"\n'
            + ("b" * 300)
            + '", "k": 1}',
            ("bbbbbb",),
            ("[REDACTED]", "k"),
        ),
        (
            "boundary_16250_escaped_multiline_value",
            '{"log": "{\\"secret\\": \\"first\\" '
            + ("a" * 16250)
            + '{\\"password\\": \\"x\\" \\"y\\"\\n'
            + ("b" * 300)
            + '\\", \\"k\\": 1}"}',
            ("bbbbbb",),
            ("[REDACTED]", "k"),
        ),
    ):
      with self.subTest(boundary_shape=boundary_label):
        out = scrub_sensitive_text(payload)
        for token in forbidden_tokens:
          self.assertNotIn(token, out)
        for token in required_tokens:
          self.assertIn(token, out)

    for budget_label, budget_payload, expected_tail in (
        (
            "repeated_malformed_with_long_tail",
            '{"password": "x" a ' * 2000 + "b" * 20000,
            "bbbbb",
        ),
        (
            "repeated_malformed_with_trailing_object",
            '{"password": "x" a ' * 2000 + ' {"k": "v"}',
            '{"k": "v"}',
        ),
        (
            "repeated_malformed_nested_kv",
            '{"password": "x" {"k": "v"} ' * 1600,
            '{"k": "v"}',
        ),
    ):
      with self.subTest(budget_shape=budget_label):
        out, elapsed = _timed_scrub_median_sec(
            scrub_sensitive_text, budget_payload
        )
        self.assertLess(elapsed, 5.0, f"{budget_label} took {elapsed:.3f}s")
        self.assertIn("[REDACTED]", out)
        self.assertIn(expected_tail, out)

    for sample, expected in (
        (
            '{"secret":\n'
            '"SampleMarker_password\': "alpha" {"a": "b", "c": "d"}'
            ' S3CR3T_BETA", "other": 1}',
            '{"secret":\n"[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" {"a": "b", "c": "d"} S3CR3T_BETA",'
            ' "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            r'{"log": "{\"password\": \"alpha\" {\"a\": \"b\", \"c\": \"d\"} '
            r'S3CR3T_BETA\", \"other\": 1}"}',
            r'{"log":"{\"password\": \"[REDACTED]\", \"other\": 1}"}',
        ),
        (
            '{"password": "alpha" [{"a": "b", "c": "d"}] S3CR3T_BETA",'
            ' "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "val" "a"\n} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "val" "a"\n] S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            r"{\"password\": \"val\" \"a\"\n} S3CR3T\", \"other\": 1}",
            r"{\"password\": \"[REDACTED]\", \"other\": 1}",
        ),
        (
            '{"a": \'bad\', "password": "alpha"} S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"secret":\n"password\': "alpha"\n} S3CR3T_BETA",'
            '"error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            'password: "SampleMarker_password\': one\ntwo"',
            'password: "[REDACTED]"',
        ),
        (
            '{"password":\n"SampleMarker_password\': 1) secret\ntwo"}',
            '{"password":\n"[REDACTED]"}',
        ),
        (
            '{"password":\n"SampleMarker_password\': 1) secret\ntwo",'
            ' "error": "ok"}',
            '{"password":\n"[REDACTED]", "error": "ok"}',
        ),
        (
            'auth:hunter2:{"secret": "S3CR3T"}',
            'auth:[REDACTED]"secret":"[REDACTED]"}',
        ),
        (
            'auth:hunter2: {"secret": "S3CR3T"}',
            'auth:[REDACTED] {"secret":"[REDACTED]"}',
        ),
        (
            "credentials:hunter2:[1, 2]",
            "credentials:[REDACTED], 2]",
        ),
        (
            'auth:hunter2: "password": "S3CR3T"',
            'auth:[REDACTED] "password": "[REDACTED]"',
        ),
        (
            'secrets:hunter2:{"k": "S3CR3T"}',
            'secrets:[REDACTED]"k": "S3CR3T"}',
        ),
        (
            'credentials:hunter2: {"k": "S3CR3T"}',
            'credentials:[REDACTED] {"k": "S3CR3T"}',
        ),
        (
            'auth:v1:hunter2:{"k": "S3CR3T"}',
            'auth:[REDACTED]"k": "S3CR3T"}',
        ),
        (
            'auth:v1:{"secret": "S3CR3T"}',
            "auth:v1:[REDACTED]",
        ),
        (
            'auth:my-service/v1.0:password="SampleMarker"',
            'auth:my-service/v1.0:password="[REDACTED]"',
        ),
        (
            'auth:v1.0:password="SampleMarker"',
            'auth:v1.0:password="[REDACTED]"',
        ),
        (
            'auth:tenant/2:password="SampleMarker"',
            'auth:tenant/2:password="[REDACTED]"',
        ),
        (
            'auth:api.v1.2:password="SampleMarker"',
            'auth:api.v1.2:password="[REDACTED]"',
        ),
        (
            'auth:v1/2026:password="SampleMarker"',
            'auth:v1/2026:password="[REDACTED]"',
        ),
        (
            'auth:127.0.0.1:password="SampleMarker"',
            'auth:127.0.0.1:password="[REDACTED]"',
        ),
        (
            "endpoint: 1.0/2.0=ok",
            "endpoint: 1.0/2.0=ok",
        ),
        (
            "path: 127.0.0.1:8080=ok",
            "path: 127.0.0.1:8080=ok",
        ),
        (
            "date: 2026.11/27=ok",
            "date: 2026.11/27=ok",
        ),
    ):
      with self.subTest(sample=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    for exhaustion_label, payload in (
        (
            "chunked_nested_kv_20x300",
            ('{"password": "a" {"k": "v"} ' + ("x" * 300) + " ") * 20
            + '{"password": "b" S3CR3T"}',
        ),
        (
            "chunked_nested_kv_9x2200",
            ('{"password": "a" {"k": "v"} ' + ("x" * 2200) + " ") * 9
            + '{"password": "b" S3CR3T"}',
        ),
        (
            "chunked_quoted_20x300",
            ('{"password": "a" "q" ' + ("x" * 300) + " ") * 20
            + '{"password": "b" S3CR3T"}',
        ),
        (
            "repeated_nested_kv_44",
            '{"password": "a" {"k": "v"} ' * 44 + '{"password": "b" S3CR3T"}',
        ),
        (
            "repeated_short_pwd_45",
            '{"pwd":"a"b{' * 45 + ' {"password": "b" S3CR3T"}',
        ),
    ):
      with self.subTest(exhaustion_shape=exhaustion_label):
        out = scrub_sensitive_text(payload)
        self.assertNotIn("S3CR3T", out)
        self.assertIn("[REDACTED]", out)

    for reps in (1, 4, 5, 20):
      with self.subTest(long_gap_secret_reps=reps):
        a20k = (
            '{"password": "x" {{ "q"}, oops ' * reps
            + ("a" * 20000)
            + ' { "secret":\n"SampleMarker_password\': "alpha" '
            + ("b" * 100)
            + ' S3CR3T_BETA"}'
        )
        out = scrub_sensitive_text(a20k)
        self.assertNotIn("alpha", out)
        self.assertNotIn("S3CR3T_BETA", out)
        self.assertNotIn("bbbbbb", out)

    for reps in (1, 5, 20):
      with self.subTest(long_gap_password_reps=reps):
        b20k = (
            '{"password": "x" { "q"}, ' * reps
            + ("a" * 20000)
            + ' {"password": "alpha" '
            + ("b" * 100)
            + ' S3CR3T_BETA"}'
        )
        out = scrub_sensitive_text(b20k)
        self.assertNotIn("alpha", out)
        self.assertNotIn("S3CR3T_BETA", out)
        self.assertNotIn("bbbbbb", out)

    for scaling_label, payload in (
        (
            "repeated_nested_kv_1600_tail",
            ('{"password": "x" {"k": "v"} ' * 1600)
            + '{"password": "b" S3CR3T"}',
        ),
        (
            "escaped_nested_kv_1600_tail",
            (r"{\"password\": \"x\" {\"k\": \"v\"} " * 1600)
            + r"{\"password\": \"b\" S3CR3T\"}",
        ),
        (
            "backslash_scaling_unescaped",
            ('{"password": "a" { "q"}, ' * 253)
            + ("\\" * 64000)
            + ' {"password": "b" S3CR3T"}',
        ),
        (
            "backslash_scaling_escaped",
            (r"{\"password\": \"a\" { \"q\"}, " * 253)
            + ("\\" * 64000)
            + r" {\"password\": \"b\" S3CR3T\"}",
        ),
    ):
      with self.subTest(scaling_shape=scaling_label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{scaling_label} took {elapsed:.3f}s")
        self.assertNotIn("S3CR3T", out)

  def test_scrub_outer_prose_and_brace_continuation_regressions(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    for sample, expected in (
        (
            '{"a": \'bad\', "password": "alpha"}\nS3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            r"{\"password\": \"alpha\"}\nS3CR3T\", \"other\": 1}",
            r"{\"password\": \"[REDACTED]\", \"other\": 1}",
        ),
        (
            '{"a": \'bad\', "password": "alpha"} '
            'foo \\"bar" S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            r"{\"a\": \'bad\', \"password\": \"alpha\"} "
            r"foo \\\"bar\" S3CR3T\", \"other\": 1}",
            r"{\"a\": \'bad\', \"password\": \"[REDACTED]\", \"other\": 1}",
        ),
        (
            '{"a": \'bad\', "password": "alpha"} '
            + ("x" * 4200)
            + ' S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"a": \'bad\', "password": "alpha"} '
            '"unclosed\nS3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" {"re": "a{1,3"} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"secret":\n"SampleMarker_password\': "alpha" '
            '{ S3CR3T_BETA","error_code":"CARD_EXPIRED"}',
            '{"secret":\n"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            '{"password": "val" "{" S3CR3T_BETA", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "val" "[" S3CR3T_BETA", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" [ {"a": "b"} S3CR3T_BETA", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
    ):
      with self.subTest(sample=sample[:80]):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    for payload, forbidden in (
        (
            '{"password": "alpha" } outer\nS3CR3T_BETA", "other": 1}',
            ("S3CR3T_BETA",),
        ),
        (
            '{"password": "alpha" } '
            + ("b" * 4100)
            + ' S3CR3T_BETA", "other": 1}',
            ("S3CR3T_BETA", "bbbb"),
        ),
    ):
      with self.subTest(outer_prose=payload[:64]):
        out = scrub_sensitive_text(payload)
        self.assertIn("[REDACTED]", out)
        self.assertIn('"other": 1', out)
        for token in forbidden:
          self.assertNotIn(token, out)

    jsonl_tail = (
        '{"password": "SECRET1"\n{"msg": "keep_me"}\nnote: "benign_text"'
    )
    jsonl_expected = (
        '{"password": "[REDACTED]"\n{"msg": "keep_me"}\nnote: "benign_text"'
    )
    for prefix in ("", '{"ok":1}\n' * 32):
      with self.subTest(jsonl_prefix_len=len(prefix)):
        self.assertEqual(
            scrub_sensitive_text(prefix + jsonl_tail),
            prefix + jsonl_expected,
        )

    for sample in (
        '{"password": "a" "b { S3CR3T"}',
        '{"password": "a" "b { S3CR3T"',
        '{"password": "a" "b [ S3CR3T"}',
        r"{\"password\": \"a\" \"b { S3CR3T\"}",
        '{"password": "a" "b {{ S3CR3T"}',
        '{"password": "a" {"b": 1} S3CR3T"',
    ):
      with self.subTest(brace_sample=sample):
        out = scrub_sensitive_text(sample)
        self.assertNotIn("S3CR3T", out)
        self.assertIn("[REDACTED]", out)

    nested_escaped = (
        r'{"log": "{\"password\": \"alpha\" '
        r'{\"k\": \"{\"} S3CR3T\", \"other\": 1}"}'
    )
    out = scrub_sensitive_text(nested_escaped)
    self.assertNotIn("S3CR3T", out)
    self.assertIn("[REDACTED]", out)
    self.assertIn("other", out)

  def test_scrub_multiline_and_unclosed_key_regressions(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    multiline_cases = (
        (
            '{"password":\n"SampleMarker_password\': line1\n'
            'he said "phrase" S3CR3T", "error_code": "CARD_EXPIRED"}'
        ),
        (
            '{"password":\n"SampleMarker_password\': one\n'
            '\'two\': S3CR3T", "error_code": "CARD_EXPIRED"}'
        ),
    )
    for prefix in ("", '{"ok":1} ' * 32):
      for idx, payload in enumerate(multiline_cases):
        with self.subTest(prefix_len=len(prefix), case_idx=idx):
          out = scrub_sensitive_text(prefix + payload)
          self.assertNotIn("SampleMarker", out)
          self.assertNotIn("S3CR3T", out)
          self.assertIn('"error_code": "CARD_EXPIRED"', out)

    for payload in (
        '{"msg": "unclosed_val, "' + ("a" * 1020) + '.password": "S3CR3T"}',
        r'{"log": "{\"msg\": \"unclosed_val, \"'
        + ("a" * 1020)
        + r'.password\": \"S3CR3T\"}"}',
        '{"msg": "unclosed_val, " password": "S3CR3T"}',
        r'{"log": "{\"msg\": \"unclosed_val, \" password\": \"S3CR3T\"}"}',
    ):
      with self.subTest(unclosed_key=payload[:64]):
        out = scrub_sensitive_text(payload)
        self.assertNotIn("S3CR3T", out)
        self.assertIn("[REDACTED]", out)

    benign = '{"msg": "hello " " world: ok"}'
    self.assertEqual(scrub_sensitive_text(benign), benign)

  def test_scrub_next_line_lookalikes_and_numeric_tail_parity(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    for sample, expected in (
        (
            'password:\n"SampleMarker_password\': one\ntwo"',
            'password:\n"[REDACTED]"',
        ),
        (
            'password:\n  "SampleMarker_password\': one\ntwo"',
            'password:\n  "[REDACTED]"',
        ),
        (
            'password =\n"SampleMarker_password\': one\ntwo"',
            'password =\n"[REDACTED]"',
        ),
        (
            "password:\n'SampleMarker_password\": one\ntwo'",
            "password:\n'[REDACTED]'",
        ),
        (
            'auth: v1:\n"SampleMarker_password\': one\ntwo"',
            'auth: v1:\n"[REDACTED]"',
        ),
        (
            'auth:\nhunter2/v1: "password": "S3CR3T"',
            'auth:\n[REDACTED] "password": "[REDACTED]"',
        ),
        (
            'auth:\nhunter2/prod: "password": "S3CR3T"',
            'auth:\n[REDACTED] "password": "[REDACTED]"',
        ),
        (
            'credentials:\nhunter2/v1: "secret": "S3CR3T"',
            'credentials:\n[REDACTED] "secret": "[REDACTED]"',
        ),
        (
            "auth: v1: status.200=ok",
            "auth: v1: status.200=ok",
        ),
        (
            "auth: err/404=not_found",
            "auth: [REDACTED]",
        ),
        (
            "auth: v1.0=ok",
            "auth: [REDACTED]",
        ),
        (
            "auth:v1.0:status=ok",
            "auth:v1.0:status=ok",
        ),
        (
            "auth:127.0.0.1:status=ok",
            "auth:127.0.0.1:status=ok",
        ),
        (
            "auth:tenant/2:status=ok",
            "auth:tenant/2:status=ok",
        ),
        (
            "auth:v1/2026:status=ok",
            "auth:v1/2026:status=ok",
        ),
        (
            "auth:api.v1.2:status=ok",
            "auth:api.v1.2:status=ok",
        ),
        (
            "auth:v1.0:token_count=3",
            "auth:v1.0:token_count=3",
        ),
        (
            "auth:127.0.0.1:token_count=3",
            "auth:127.0.0.1:token_count=3",
        ),
        (
            "auth:v1.0:error_code=CARD_EXPIRED",
            "auth:v1.0:error_code=CARD_EXPIRED",
        ),
        (
            "auth:hunter2:status=ok",
            "auth:[REDACTED]",
        ),
        (
            "auth/hunter2:status=ok",
            "auth/hunter2:[REDACTED]",
        ),
    ):
      with self.subTest(sample=sample):
        self.assertEqual(scrub_sensitive_text(sample), expected)

  def test_scrub_linear_scaling_prose_and_unclosed_quotes(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    for scaling_label, payload in (
        (
            "prose_same_line_no_sp_brace_6400",
            '{"password": "S3CR3T"} oops ' * 6400,
        ),
        (
            "prose_esc_same_line_no_sp_brace_6400",
            '{"log": "' + r"{\"password\": \"S3CR3T\"} oops " * 6400 + '"}',
        ),
        (
            "repeated_brace_long_tail_1600",
            '{"password": "S3CR3T"} oops ' * 1600 + ("a" * 10000),
        ),
        (
            "repeated_unclosed_quote_opens_kv",
            ('{"msg": "unclosed ' + ("a" * 40)) * 400
            + '", "password": "S3CR3T"}',
        ),
        (
            "repeated_unclosed_edq_quote_opens_kv",
            (r"\"x\" " + r"\\\"y") * 800 + " password=S3CR3T",
        ),
    ):
      with self.subTest(scaling_shape=scaling_label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{scaling_label} took {elapsed:.3f}s")
        self.assertNotIn("S3CR3T", out)
        self.assertIn("[REDACTED]", out)

  def test_scrub_nested_delegation_brace_prose_and_version_word_redactions(
      self,
  ):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    exact_cases = (
        (
            '{"secret":\n"note\': "S3CR3T_VAL_1", "other": 1}',
            '{"secret":\n"[REDACTED]", "other": 1}',
        ),
        ("auth:letmein/1:status=ok", "auth:[REDACTED]"),
        ("auth:letmein.2:status=ok", "auth:[REDACTED]"),
        ("auth:opensesame/2026:status=ok", "auth:[REDACTED]"),
        ("auth:letmein/v1.0:status=ok", "auth:[REDACTED]"),
        (
            'auth:letmein/1: "password": "S"',
            'auth:[REDACTED] "password": "[REDACTED]"',
        ),
        ("auth:letmein/1: status: ok", "auth:[REDACTED] status: ok"),
        (
            'credentials:opensesame/2026: "secret": "S"',
            'credentials:[REDACTED] "secret": "[REDACTED]"',
        ),
        (
            'token:letmein.1: "secret": "S"',
            'token:[REDACTED] "secret": "[REDACTED]"',
        ),
        ("password:tenant/2:status=ok", "password:tenant/2:status=ok"),
        ("password:v1/2026:status=ok", "password:v1/2026:status=ok"),
        ("auth:shard.3:status=ok", "auth:[REDACTED]"),
        ("auth:region/2:status=ok", "auth:region/2:status=ok"),
        ("auth:zone-1.2:status=ok", "auth:[REDACTED]"),
        ("auth:cluster/2:status=ok", "auth:cluster/2:status=ok"),
        ("auth:service.3:status=ok", "auth:service.3:status=ok"),
        (
            '{"a": \'bad\', "password": "alpha"} foo {"x": 1} S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" "x"} {"k": 1} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"a": \'bad\', "password": "alpha"} foo \\" S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"a": \'bad\', "password": "alpha"} foo \\"bar" S3CR3T", "other": 1}',
            '{"a": \'bad\', "password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha"\n{"k": "v"} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" oops\n{"k": "v"} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha"} log "hi", "u":"a"',
            '{"password":"[REDACTED]"} log "hi", "u":"a"',
        ),
        (
            '{"password": "alpha" {"re": "line1\n{line2"} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            '{"password": "alpha" {\'k\': \'{\'} S3CR3T", "other": 1}',
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            'password: "SampleMarker_password\': "alpha", "other": 1\ntwo"',
            'password: "[REDACTED]"alpha", "other": 1\ntwo"',
        ),
        (
            '{"password":\n"SampleMarker_password\': one\nauth: hello S3CR3T", "error_code": "CARD_EXPIRED"}',
            '{"password":\n"[REDACTED]", "error_code": "CARD_EXPIRED"}',
        ),
        (
            '{"secret":\n"SampleMarker_password\': one", "error_code": "CARD_EXPIRED"}',
            '{"secret":"[REDACTED]","error_code":"CARD_EXPIRED"}',
        ),
        (
            'auth: credentials:\n  "password\': "S"\n' * 4,
            'auth: credentials:\n  "password\': "[REDACTED]"\n' * 4,
        ),
    )
    for sample, expected in exact_cases:
      with self.subTest(sample=sample[:80]):
        self.assertEqual(scrub_sensitive_text(sample), expected)

    multi_elem_cases = (
        (
            '{"secret":\n"password\': "S3CR3T_VAL_1", {"secret":\n"password\': "S3CR3T_VAL_2"',
            ("S3CR3T_VAL_1", "S3CR3T_VAL_2"),
            ("[REDACTED]",),
        ),
        (
            '{"secret":\n"password\': "S3CR3T_VAL_1", {"secret":\n"password\': "S3CR3T_VAL_2"}',
            ("S3CR3T_VAL_1", "S3CR3T_VAL_2"),
            ("[REDACTED]",),
        ),
        (
            '{"secret":\n"note\': "S3CR3T_VAL_1", {"secret":\n"note\': "S3CR3T_VAL_2"',
            ("S3CR3T_VAL_1", "S3CR3T_VAL_2"),
            ("[REDACTED]",),
        ),
        (
            r'{"log": "{\"a\": \'bad\', \"password\": \"alpha\"} foo {\"x\": 1} S3CR3T\", \"other\": 1}"',
            ("S3CR3T",),
            ("[REDACTED]", "other"),
        ),
        (
            r'{"log": "{\"a\": \'bad\', \"password\": \"alpha\"} foo \\\" S3CR3T\", \"other\": 1}"',
            ("S3CR3T",),
            ("[REDACTED]", "other"),
        ),
        (
            r'{"log": "{\"password\": \"alpha\" {\'k\': \'{\'} S3CR3T\", \"other\": 1}"}',
            ("S3CR3T",),
            ("[REDACTED]", "other"),
        ),
    )
    for payload, forbidden, required in multi_elem_cases:
      with self.subTest(multi_elem=payload[:80]):
        out = scrub_sensitive_text(payload)
        for token in forbidden:
          self.assertNotIn(token, out)
        for token in required:
          self.assertIn(token, out)

  def test_scrub_linear_scaling_nested_json_candidates(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    for scaling_label, payload, required, forbidden in (
        (
            "enclosing_candidates_32k",
            ('{"secret":\n"password\': "S3CR3T", {"other": 1}\n' * 800)[:32000],
            (),
            (),
        ),
        (
            "plain_note_candidates_32k",
            ('{"secret":\n"note\': "S3CR3T", ' * 1200)[:32000],
            (),
            (),
        ),
        (
            "long_ml_quoted_brace_4k",
            '{"password": "alpha" {"re": "x'
            + ("\ny" * 4000)
            + '"} S3CR3T", "other": 1}',
            ('"other": 1',),
            ("y\ny",),
        ),
    ):
      with self.subTest(scaling_shape=scaling_label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{scaling_label} took {elapsed:.3f}s")
        self.assertNotIn("S3CR3T", out)
        self.assertIn("[REDACTED]", out)
        for token in required:
          self.assertIn(token, out)
        for token in forbidden:
          self.assertNotIn(token, out)

  def test_scrub_multiline_continuation_delegation_and_uppercase_ns(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    prefix_32 = '{"ok":1} ' * 32
    premature_payload = (
        '{"a": \'bad\', "password": "alpha"} foo '
        '{"re": "line1\n}line2"} S3CR3T", "other": 1}'
    )
    premature_expected = '{"a": \'bad\', "password": "[REDACTED]", "other": 1}'
    exact_cases = (
        (
            "line3_close_quote_auth_hdr",
            (
                '{"password":\n"SampleMarker_password\': one\n'
                'auth: hello\nS3CR3T", "error_code": "CARD_EXPIRED"}'
            ),
            '{"password":\n"[REDACTED]", "error_code": "CARD_EXPIRED"}',
        ),
        (
            "line3_close_quote_api_key_hdr",
            (
                '{"password":\n"SampleMarker_password\': one\n'
                'api_key: hello\nS3CR3T", "error_code": "CARD_EXPIRED"}'
            ),
            '{"password":\n"[REDACTED]", "error_code": "CARD_EXPIRED"}',
        ),
        (
            "delegation_guard_comma_obj",
            '{"secret":\n"password\': S3CR3T_1\nS3CR3T_2", {"other": 1}',
            '{"secret":\n"[REDACTED]", {"other": 1}',
        ),
        (
            "delegation_guard_space_comma_obj",
            '{"secret":\n"password\': S3CR3T_1\nS3CR3T_2" , {"other": 1}',
            '{"secret":\n"[REDACTED]" , {"other": 1}',
        ),
        (
            "delegation_guard_quoted_child",
            '{"secret":\n"password\': "S3CR3T_1" S3CR3T_2", {"other": 1}',
            '{"secret":\n"[REDACTED]", {"other": 1}',
        ),
        (
            "embedded_multiline_auth_open_brace",
            (
                '{"password": "alpha" {"re": "line1\n'
                'auth: { public"} , "other": "keep"}'
            ),
            (
                '{"password": "[REDACTED]" {"re": "line1\n'
                'auth: [REDACTED]"} , "other": "keep"}'
            ),
        ),
        (
            "embedded_multiline_auth_open_brace_escaped",
            (
                '{"log": "{\\"password\\": \\"alpha\\" '
                '{\\"re\\": \\"line1\nauth: { public\\"} , '
                '\\"other\\": \\"keep\\"}"}'
            ),
            (
                '{"log": "{\\"password\\": \\"[REDACTED]\\" '
                '{\\"re\\": \\"line1\nauth: [REDACTED]\\"} , '
                '\\"other\\": \\"keep\\"}"}'
            ),
        ),
        (
            "embedded_multiline_auth_ok_tail_secret",
            (
                '{"password": "alpha" {"re": "line1\n'
                'auth: ok"} S3CR3T", "other": 1}'
            ),
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            "embedded_multiline_close_brace_tail_secret",
            (
                '{"password": "alpha" {"re": "line1\n}", "k": "v"} '
                'S3CR3T", "other": 1}'
            ),
            '{"password": "[REDACTED]", "other": 1}',
        ),
        (
            "embedded_multiline_close_brace_double_close",
            '{"password": "alpha" {"re": "line1\n}", "k": "v"}}',
            '{"password": "[REDACTED]" {"re": "line1\n}", "k": "v"}}',
        ),
        (
            "premature_close_brace_depth1_multiline",
            premature_payload,
            premature_expected,
        ),
        (
            "premature_close_brace_depth1_with_prefix",
            prefix_32 + premature_payload,
            prefix_32 + premature_expected,
        ),
        (
            "uppercase_ns_numeric_tail",
            "auth:OPENSESAME/2:status=ok",
            "auth:[REDACTED]",
        ),
        (
            "uppercase_ns_numeric_tail_before_password",
            'auth:OPENSESAME/2: "password": "S"',
            'auth:[REDACTED] "password": "[REDACTED]"',
        ),
        (
            "safe_env_ns_numeric_tail",
            "auth:prod/2:status=ok",
            "auth:prod/2:status=ok",
        ),
    )
    for label, payload, expected in exact_cases:
      with self.subTest(label=label):
        self.assertEqual(scrub_sensitive_text(payload), expected)

    marker_cases = (
        (
            "escaped_line3_close_quote_auth_hdr",
            (
                '{"log": "{\\"password\\":\\n\\"SampleMarker_password\\\': '
                'one\\nauth: hello\\nS3CR3T\\", '
                '\\"error_code\\": \\"CARD_EXPIRED\\"}"}'
            ),
            ("CARD_EXPIRED", "[REDACTED]"),
            ("S3CR3T", "SampleMarker"),
        ),
        (
            "two_block_continuation_preserves_error_code",
            (
                '{"secret":\n"password\': S3CR3T\n'
                '{"secret":\n"password\': S3CR3T\nCARD_EXPIRED\nend"'
            ),
            ("CARD_EXPIRED",),
            ("S3CR3T",),
        ),
        (
            "escaped_delegation_guard_quoted_child",
            (
                r'{"log": "{\"secret\":\n\"password\': '
                r'\"S3CR3T_1\" S3CR3T_2\", {\"other\": 1}"}'
            ),
            ("other", "[REDACTED]"),
            ("S3CR3T_1", "S3CR3T_2"),
        ),
        (
            "escaped_delegation_guard_multiline_child",
            (
                '{"log": "{\\"secret\\":\n\\"password\': '
                'S3CR3T_1\nS3CR3T_2\\", {\\"other\\": 1}"}'
            ),
            ("other", "[REDACTED]"),
            ("S3CR3T_1", "S3CR3T_2"),
        ),
        (
            "escaped_embedded_multiline_close_brace",
            (
                r'{"log": "{\"password\": \"alpha\" '
                r"{\"re\": \"line1\n}\", \"k\": \"v\"} "
                r'S3CR3T\", \"other\": 1}"}'
            ),
            ("other", "[REDACTED]"),
            ("S3CR3T",),
        ),
    )
    for label, payload, required, forbidden in marker_cases:
      with self.subTest(label=label):
        out = scrub_sensitive_text(payload)
        for token in required:
          self.assertIn(token, out)
        for token in forbidden:
          self.assertNotIn(token, out)

  def test_scrub_linear_scaling_escaped_quotes_and_continuations(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    cases = (
        (
            "esq_in_brace_bomb_32k",
            (
                r'{"log": "{\"password\": \"alpha\" '
                + (r"{\'k\': \'x " * 1070)
                + r'\"}"}'
            ),
            ("[REDACTED]",),
            ("alpha",),
        ),
        (
            "brace_open_then_esc_q_32k",
            (
                '{"secret": "alpha" '
                + ('} {"k": 1} \\" ' * 2285)
                + ' "end", "other": 1}'
            ),
            ('"other": 1',),
            ("alpha",),
        ),
        (
            "brace_open_esc_q_pairs_32k",
            (
                '{"secret": "alpha" '
                + ('} {"k": 1} \\" } {"k": 1} ' * 1450)
                + ' "end", "other": 1}'
            ),
            ('"other": 1',),
            ("alpha",),
        ),
        (
            "brace_open_esc_q_escaped_mode_32k",
            (
                '{"log": "'
                + r"{\"secret\": \"alpha\" "
                + (r"} {\"k\": 1} \\\" " * 2000)
                + r' \"end\", \"other\": 1}"}'
            ),
            ("other",),
            ("alpha",),
        ),
        (
            "cont_plain_card_expired_end_32k",
            (
                ('{"secret":\n"password\': S3CR3T\n' * 1100)
                + 'CARD_EXPIRED\nend"'
            ),
            ("CARD_EXPIRED",),
            ("S3CR3T",),
        ),
        (
            "cont_plain_distant_hdr_32k",
            ('{"secret":\n"password\': S3CR3T\n' * 1100) + "x\npassword: z",
            (),
            ("S3CR3T",),
        ),
        (
            "repeated_auth_oauth2_creds_nl_4k",
            "auth: oauth2:\n  credentials: ok\n" * 4000,
            ("credentials: [REDACTED]",),
            (),
        ),
        (
            "repeated_auth_v1_v2_space_colon_4k",
            "auth: v1: v2: ok\n" * 4000,
            ("auth: v1: v2: [REDACTED]",),
            (),
        ),
    )
    for label, payload, required, forbidden in cases:
      with self.subTest(label=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 5.0, f"{label} took {elapsed:.3f}s")
        for token in required:
          self.assertIn(token, out)
        for token in forbidden:
          self.assertNotIn(token, out)

  def test_scrub_deep_multiline_long_mismatched_and_pretty_continuations(self):
    from analytics.trajectory_extractor import _scrub_sensitive_kv_in_text  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text

    exact_cases = [
        (
            "delegated_child_kv_before_eof_nl",
            '"password":\n"password\': S3CR3T_1\n\nERROR: CARD_EXPIRED"\n',
            '"password":\n"password\': [REDACTED]\n\nERROR: CARD_EXPIRED"\n',
        ),
        (
            "delegated_child_kv_before_nl_brace",
            '{"password":\n"password\': S3CR3T_1\n\nERROR: CARD_EXPIRED"\n}',
            '{"password":\n"password\': [REDACTED]\n\nERROR: CARD_EXPIRED"\n}',
        ),
        (
            "delegated_child_kv_before_comma_obj",
            (
                '{"password":\n"password\': S3CR3T_1\n\n'
                'ERROR: CARD_EXPIRED", {"other": 1}'
            ),
            (
                '{"password":\n"password\': [REDACTED]\n\n'
                'ERROR: CARD_EXPIRED", {"other": 1}'
            ),
        ),
        (
            "delegated_prefixed_child_kv_before_comma_obj",
            (
                '{"password":\n"SampleMarker_password\': S3CR3T_1\n\n'
                'ERROR: CARD_EXPIRED", {"other": 1}'
            ),
            (
                '{"password":\n"SampleMarker_password\': [REDACTED]\n\n'
                'ERROR: CARD_EXPIRED", {"other": 1}'
            ),
        ),
        (
            "pretty_nl_before_brace_multiline_auth",
            (
                '{\n  "password":\n"SampleMarker_password\': one\n'
                'auth: hello\nS3CR3T"\n}'
            ),
            '{\n  "password":\n"[REDACTED]"\n}',
        ),
        (
            "pretty_nl_before_brace_inline_auth",
            (
                '{\n  "password":\n"SampleMarker_password\': one\n'
                'auth: hello S3CR3T"\n}'
            ),
            '{\n  "password":\n"[REDACTED]"\n}',
        ),
        (
            "pretty_nl_before_comma_multiline_auth",
            (
                '{\n  "password":\n"SampleMarker_password\': one\n'
                'auth: hello\nS3CR3T"\n  ,\n  "other": "keep"\n}'
            ),
            '{\n  "password":\n"[REDACTED]"\n  ,\n  "other": "keep"\n}',
        ),
        (
            "multiline_close_open_brace_boundary",
            (
                '{"password": "alpha" {"re": "line1\n}\n{ keep"} '
                ', "other": "keep"}'
            ),
            (
                '{"password": "[REDACTED]" {"re": "line1\n}\n{ keep"} '
                ', "other": "keep"}'
            ),
        ),
        (
            "long_container_token_non_sensitive",
            ("org_" * 36) + "auth: status=ok",
            ("org_" * 36) + "auth: status=ok",
        ),
    ]
    for label, payload, expected in exact_cases:
      with self.subTest(case=label):
        self.assertEqual(scrub_sensitive_text(payload), expected)

    self.assertEqual(
        _scrub_sensitive_kv_in_text(
            '{"note": "line1\npassword: S3CR3T_DIRECT\nline3"}',
            _depth=3,
        ),
        '{"note": "line1\npassword: [REDACTED]\nline3"}',
    )

    marker_cases = [
        (
            "long_container_token_sensitive_kv",
            ("org_" * 36) + "auth: password=S3CR3T",
            ("[REDACTED]", ("org_" * 36) + "auth:"),
            ("S3CR3T",),
        ),
        (
            "deep_3layer_json_password_colon",
            (
                r'{"a": "{\"b\": \"{\\\"c\\\": \\\"{\\\\\\\"note\\\\\\\": '
                r'\\\\\\\"line1\\\\\\\\npassword: S3CR3T\\\\\\\"}\\\"}\"}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "deep_3layer_json_token_eq",
            (
                r'{"a": "{\"b\": \"{\\\"c\\\": \\\"{\\\\\\\"note\\\\\\\": '
                r'\\\\\\\"line1\\\\\\\\ntoken=S3CR3T\\\\\\\"}\\\"}\"}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "deep_3layer_json_prefixed_password_eq",
            (
                r'{"a": "{\"b\": \"{\\\"c\\\": \\\"{\\\\\\\"note\\\\\\\": '
                r'\\\\\\\"line1\\\\\\\\nfoo password=S3CR3T\\\\\\\"}\\\"}\"}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "deep_3layer_json_outer_wrapper",
            (
                r'{"outer": {"a": "{\"b\": \"{\\\"c\\\": '
                r"\\\"{\\\\\\\"note\\\\\\\": "
                r'\\\\\\\"line1\\\\\\\\npassword: S3CR3T\\\\\\\"}\\\"}\"}"}}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "deep_3layer_escaped_single_quote",
            (
                r'step1="step2=\"step3=\\\\\"{'
                r"'note': 'line1\\npassword: S3CR3T_SQ3X\\nline3'"
                r'}\\\\\"\""'
            ),
            ("[REDACTED]", "line3"),
            ("S3CR3T_SQ3X",),
        ),
        (
            "deep_3layer_truncated_prefix",
            (
                r'step1="step2=\"step3=\\\\\"{\\\\\"trunc\\\\\": , '
                r"\\\\\"note\\\\\": \\\\\"line1\\n"
                r'password: S3CR3T_TRUNC3\\nline3\\\\\"}\\\\\"\""'
            ),
            ("[REDACTED]", "line3"),
            ("S3CR3T_TRUNC3",),
        ),
        (
            "deep_3layer_branch_b_escaped_json",
            (
                r'step1="step2=\"step3=\\\\\"prefix {\\\\\\"note\\\\\\": '
                r'\\\\\\"line1\\npassword: S3CR3T_BD3\\nline3\\\\\\"}\\\\\"\""'
            ),
            ("[REDACTED]", "line3"),
            ("S3CR3T_BD3",),
        ),
        (
            "deep_3layer_branch_b_inline_kv",
            (
                r'step1="step2=\"step3=\\\\\"prefix {\\\\\\"note\\\\\\": '
                r'\\\\\\"line1\\npassword=S3CR3T_BD3\\nline3\\\\\\"}\\\\\"\""'
            ),
            ("[REDACTED]", "line3"),
            ("S3CR3T_BD3",),
        ),
        (
            "long_mismatched_key_257_json_log",
            (
                r'{"log": "{\"note\": \"hello\"'
                + ("a" * 248)
                + r"password\': \"S3CR3T\"}"
                + r'"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "long_mismatched_key_1025_json_log",
            (
                r'{"log": "{\"note\": \"hello\"'
                + ("a" * 1016)
                + r"password\': \"S3CR3T\"}"
                + r'"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "long_mismatched_key_257_prefix_dot",
            r"\"prefix \"" + ("a" * 248) + ".password': S3CR3T_E",
            ("[REDACTED]",),
            ("S3CR3T_E",),
        ),
        (
            "long_mismatched_key_1025_prefix_dot",
            r"\"prefix \"" + ("a" * 1016) + ".password': S3CR3T_E",
            ("[REDACTED]",),
            ("S3CR3T_E",),
        ),
        (
            "mismatched_key_delim_eq_json_log",
            r'{"log": "{\"note\": \"hello\"a=b password\': \"S3CR3T\"}"}',
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "mismatched_key_delim_brace_json_log",
            r'{"log": "{\"note\": \"hello\"a{b password\': \"S3CR3T\"}"}',
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "mismatched_key_delim_bracket_comma_json_log",
            r'{"log": "{\"note\": \"hello\"a[b,c password\': \"S3CR3T\"}"}',
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "mismatched_key_delim_eq_prefix_dot",
            r"\"prefix \"" + "foo=bar.password': S3CR3T_E",
            ("[REDACTED]",),
            ("S3CR3T_E",),
        ),
        (
            "mismatched_key_delim_brace_prefix_dot",
            r"\"prefix \"" + "foo{bar}.password': S3CR3T_E",
            ("[REDACTED]",),
            ("S3CR3T_E",),
        ),
        (
            "mismatched_key_delim_bracket_comma_prefix_dot",
            r"\"prefix \"" + "foo[bar],baz.password': S3CR3T_E",
            ("[REDACTED]",),
            ("S3CR3T_E",),
        ),
        (
            "pretty_escaped_nl_before_brace",
            (
                '{"log": "{\n  \\"password\\":\n'
                "\\\"SampleMarker_password': one\nauth: hello\n"
                'S3CR3T\\"\n}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T", "SampleMarker"),
        ),
        (
            "pretty_double_escaped_nl_before_brace",
            (
                '{"log": "{\\n  \\"password\\":\\n'
                "\\\"SampleMarker_password': one\\nauth: hello\\n"
                'S3CR3T\\"\\n}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T", "SampleMarker"),
        ),
        (
            "pretty_escaped_nl_before_comma",
            (
                '{"log": "{\n  \\"password\\":\n'
                "\\\"SampleMarker_password': one\nauth: hello\n"
                'S3CR3T\\"\n  ,\n  \\"other\\": \\"keep\\"\n}"}'
            ),
            ("[REDACTED]", "keep"),
            ("S3CR3T", "SampleMarker"),
        ),
        (
            "pretty_double_escaped_nl_before_comma",
            (
                '{"log": "{\\n  \\"password\\":\\n'
                "\\\"SampleMarker_password': one\\nauth: hello\\n"
                'S3CR3T\\"\\n  ,\\n  \\"other\\": \\"keep\\"\\n}"}'
            ),
            ("[REDACTED]", "keep"),
            ("S3CR3T", "SampleMarker"),
        ),
    ]
    for label, payload, required, forbidden in marker_cases:
      with self.subTest(case=label):
        out = scrub_sensitive_text(payload)
        for token in required:
          self.assertIn(token, out)
        for token in forbidden:
          self.assertNotIn(token, out)

  def test_scrub_linear_scaling_long_mismatched_and_pretty_bombs(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    bomb_cases = [
        (
            "esq_closed_brace_bomb_32k",
            (
                r'{"log": "{\"password\": \"alpha\" '
                + (r"{\'k\': \'x\'} " * 2000)
                + r'}"}'
            ),
            ("[REDACTED]",),
            ("alpha",),
        ),
        (
            "edq_mismatch_256_bomb_32k",
            (
                r'{"log": "'
                + (r"{\"note\": \"" + ("a" * 260) + r"\': \"x\"} ") * 110
                + r'"}'
            ),
            ("note",),
            (),
        ),
        (
            "edq_mismatch_long_delim_bomb_32k",
            (
                r'{"log": "'
                + (r"{\"a=b,c{d}e[f];" + ("z" * 260) + r"\'y\" ") * 110
                + r'"}'
            ),
            ("a=b,c{d}e[f];",),
            (),
        ),
        (
            "esq_trailing_apostrophe_bomb_32k",
            (
                r'{"log": "{\"password\": \"alpha\" '
                + (r"\"a\' " * 200)
                + (r"{\'k\': \'x " * 2000)
                + r'\"}"}'
            ),
            ("[REDACTED]",),
            ("alpha",),
        ),
        (
            "pretty_nl_seen_hdr_bomb_32k",
            ('{"secret":\n"password\': S3CR3T\nauth: hello\n' * 800) + '"\n}',
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "pretty_edq_seen_hdr_bomb_32k",
            (
                '{"log": "{\n  \\"password\\":\n'
                + ("\\\"password': S3CR3T\nauth: hello\n" * 900)
                + '\\"\n}"}'
            ),
            ("[REDACTED]",),
            ("S3CR3T",),
        ),
        (
            "comma_fallback_k4000_plain_a",
            '{"secret":\n"password\': "x", '
            + ('{"a": 1}, "y", ' * 4000)
            + 'end"}',
            ("[REDACTED]",),
            ("x", "end"),
        ),
        (
            "comma_fallback_k4000_plain_b",
            '{"secret":\n"password\': "x", {"a": 1}, '
            + ('"y", {"a": 1}, ' * 4000)
            + 'end"',
            ("[REDACTED]",),
            ("x",),
        ),
        (
            "comma_fallback_k4000_escaped",
            '{"secret":\n\\"password\': "x", '
            + ('{"a": 1}, \\"y\\", ' * 4000)
            + 'end\\"}',
            ("[REDACTED]", "end"),
            ("x",),
        ),
    ]
    for label, payload, required, forbidden in bomb_cases:
      with self.subTest(case=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(
            elapsed,
            5.0,
            f"{label} took {elapsed:.3f}s (expected < 5.0s)",
        )
        for token in required:
          self.assertIn(token, out)
        for token in forbidden:
          self.assertNotIn(token, out)

  def test_scrub_comma_fallback_escaped_nl_lb3_and_bracket_boundary(self):
    from analytics.trajectory_extractor import _is_enclosing_json_string_literal  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text

    exact_cases = [
        (
            "comma_err_marker_preserved",
            '{"secret":\n"password\': "x", {"a": 1}, "y", {"a": 1}\nERROR: CARD_EXPIRED", "other": 1}',
            '{"secret":\n"[REDACTED]", {"a": 1}\nERROR: CARD_EXPIRED", "other": 1}',
        ),
        (
            "escaped_nl_sibling_preserved",
            'prefix {"outer": "{\\"password\\":\n\\"SampleMarker_password\': one\nauth: \\"ok\\"\\n\\"other\\": \\"val\\", \\"z\\": 1\\n}"',
            'prefix {"outer": "{\\"password\\":\n\\"SampleMarker_password\': [REDACTED]\nauth: \\"[REDACTED]\\"\\n\\"other\\": \\"val\\", \\"z\\": 1\\n}"',
        ),
        (
            "escaped_nl_card_expired_preserved",
            'password: \\"SampleMarker_password\': S3CR3T_1\nERROR: CARD_EXPIRED\nauth: \\"ok\\"\\n\\"other\\": \\"val\\"\\n}',
            'password: \\"SampleMarker_password\': [REDACTED]\nERROR: CARD_EXPIRED\nauth: \\"[REDACTED]\\"\\n\\"other\\": \\"val\\"\\n}',
        ),
        (
            "lb3_nl2_comma_member_sep",
            '{"outer": "{\\"log\\": \\"{\\\\\\"password\\\\\\":\n\\\\\\"SampleMarker_password\': one\nauth: hello\nS3CR3T\\\\\\"\\\\n  ,  \\\\n  \\\\\\"other\\\\\\": \\\\\\"keep\\\\\\"}\\"}"}',
            '{"outer": "{\\"log\\": \\"{\\\\\\"password\\\\\\":\n\\\\\\"[REDACTED]\\\\\\"\\\\n  ,  \\\\n  \\\\\\"other\\\\\\": \\\\\\"keep\\\\\\"}\\"}"}',
        ),
        (
            "lb3_nl2_rbrace_sep",
            '{\\\\\\"password\\\\\\":\n\\\\\\"SampleMarker_password\': one\nauth: hello\nS3CR3T\\\\\\"}\\\\n , \\\\\\"other\\\\\\": 1}',
            '{\\\\\\"password\\\\\\":\n\\\\\\"[REDACTED]\\\\\\"}\\\\n , \\\\\\"other\\\\\\": 1}',
        ),
        (
            "multiline_rbrace_bracket_boundary_preserved",
            '{"password": "alpha" {"re": "line1\n}\n[1]"} , "other": "keep"}',
            '{"password": "[REDACTED]" {"re": "line1\n}\n[1]"} , "other": "keep"}',
        ),
    ]
    for label, payload, expected in exact_cases:
      with self.subTest(case=label):
        self.assertEqual(scrub_sensitive_text(payload), expected)

    direct_escaped = r'{"a": 1, \"password\': S3CR3T_LEAK\nauth: \"ok\"\n\"other\": \"val\"\n}'
    self.assertFalse(
        _is_enclosing_json_string_literal(
            direct_escaped,
            direct_escaped.index("S3CR3T_LEAK"),
            is_escaped_dq=True,
            lead_bs=1,
            quote_char='"',
            allow_same_line=True,
        )
    )

  def test_scrubber_b64_chains_urls_semicolon_mime_cookies_json_depth_counts_and_tails(
      self,
  ) -> None:
    import concurrent.futures  # noqa: PLC0415

    from analytics.trajectory_extractor import _ALL_SAFE_COUNT_KEYS  # noqa: PLC0415
    from analytics.trajectory_extractor import _LLM_METRIC_COUNT_KEYS  # noqa: PLC0415
    from analytics.trajectory_extractor import _NESTED_JSON_BUDGET  # noqa: PLC0415
    from analytics.trajectory_extractor import _SAFE_SMALL_COUNT_KEYS  # noqa: PLC0415
    from analytics.trajectory_extractor import is_sensitive_key  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Base64-padded multi-row scaling without RecursionError.
    b64_secret = "c2VjcmV0X3Rva2VuX3ZhbHVlX3BhZGRlZA=="
    b64_single_eq = "YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXowMTIzNDU2Nzg="
    for kind, tok in (("double_eq", b64_secret), ("single_eq", b64_single_eq)):
      for row_count in (16, 64, 128, 256, 512, 1000):
        with self.subTest(b64_kind=kind, b64_rows=row_count):
          payload = "\n".join(
              f"merchant_{i:03d}_api_key: {tok}" for i in range(row_count)
          )
          out = scrub_sensitive_text(payload)
          self.assertNotIn(tok, out)
          self.assertEqual(out.count("[REDACTED]"), row_count)

    payload_160 = "\n".join(
        f"merchant_{i:03d}_api_key: {b64_secret}" for i in range(160)
    )
    payload_640 = "\n".join(
        f"merchant_{i:03d}_api_key: {b64_secret}" for i in range(640)
    )
    out_160, dt_160 = _timed_scrub_median_sec(scrub_sensitive_text, payload_160)
    out_640, dt_640 = _timed_scrub_median_sec(scrub_sensitive_text, payload_640)
    self.assertEqual(out_160.count("[REDACTED]"), 160)
    self.assertEqual(out_640.count("[REDACTED]"), 640)
    self.assertLess(dt_640, 5.0)
    self.assertLess(dt_640 / max(dt_160, 1e-4), 8.0)

    # 2. Scalar credential '=' values vs container chains.
    for raw, expected in (
        ("password: DemoCanary=17", "password: [REDACTED]"),
        ("X-Api-Key: DemoCanary=17", "X-Api-Key: [REDACTED]"),
        ("api_key: token_pref=17", "api_key: [REDACTED]"),
        ("password:foo:bar=S3CR3T", "password:foo:bar=[REDACTED]"),
        ("auth: MyVal1=SampleMarker", "auth: MyVal1=[REDACTED]"),
    ):
      with self.subTest(scalar_eq=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 3. Single-label URL hosts vs userinfo secrets.
    for raw, expected in (
        (
            "url=postgresql://svc:fixture@db,password=before@DemoCanary,"
            "status=CARD_EXPIRED",
            "url=postgresql://svc:[REDACTED]@db,password=[REDACTED],"
            "status=CARD_EXPIRED",
        ),
        (
            "url=redis://:tok@cache;secret=abc@xyz,status=CARD_EXPIRED",
            "url=redis://:[REDACTED]@cache;secret=[REDACTED],"
            "status=CARD_EXPIRED",
        ),
    ):
      with self.subTest(single_label_url=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 4. Compound container parent + tight colon leaf.
    for raw, expected in (
        (
            'secret_config:api_key:"SampleMarker"',
            'secret_config:api_key:"[REDACTED]"',
        ),
        (
            'secret_store:api_key:"SampleMarker"',
            'secret_store:api_key:"[REDACTED]"',
        ),
        (
            "app_credentials:client_secret:'SampleMarker'",
            "app_credentials:client_secret:'[REDACTED]'",
        ),
    ):
      with self.subTest(compound_container=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 5. JSON sibling keyed with ';' (e.g. MIME content types).
    mime_cases = (
        (
            "valid_json",
            '{"password": "S3CR3T", '
            '"application/json; charset=utf-8": "ok", '
            '"error": "CARD_EXPIRED"}',
            ("S3CR3T",),
        ),
        (
            "inner_unbalanced_quote",
            '{"password": "alpha"beta", '
            '"application/json; charset=utf-8": "ok", '
            '"error": "CARD_EXPIRED"}',
            ("alpha", "beta"),
        ),
        (
            "mismatched_newline",
            '{"password":\n"alpha\', '
            '"application/json; charset=utf-8": "ok", '
            '"error": "CARD_EXPIRED"}',
            ("alpha",),
        ),
        (
            "small_obj_inner_quote",
            '{"password": "al"pha", '
            '"application/json; charset=utf-8": "ok", '
            '"error": "CARD_EXPIRED"}',
            ("pha",),
        ),
        (
            "post_budget_json",
            ('{"k":1} ' * 33) + '{"password": "S3CR3T", '
            '"application/json; charset=utf-8": "ok", '
            '"error": "CARD_EXPIRED"}',
            ("S3CR3T",),
        ),
    )
    for label, payload, forbidden in mime_cases:
      with self.subTest(semicolon_mime=label):
        out = scrub_sensitive_text(payload)
        self.assertIn("[REDACTED]", out)
        self.assertIn("application/json; charset=utf-8", out)
        self.assertIn("CARD_EXPIRED", out)
        for token in forbidden:
          self.assertNotIn(token, out)

    # 6. HTTP method + /auth routes vs /v1/password/ and /oauth/token/.
    for unchanged in (
        "GET /v1/auth: 401",
        "GET /auth: 401",
        "POST /api/v1/auth: 403",
        "GET /v1/auth/verify: CARD_EXPIRED",
    ):
      with self.subTest(http_auth_route=unchanged):
        self.assertEqual(scrub_sensitive_text(unchanged), unchanged)

    for raw, expected in (
        ("GET /v1/password/: S3CR3T", "GET /v1/password/: [REDACTED]"),
        ("GET /oauth/token/: S3CR3T", "GET /oauth/token/: [REDACTED]"),
    ):
      with self.subTest(http_secret_route=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 7. Deep nested JSON, budget fail-closed, and thread-safe ContextVar state.
    def _wrap_json_layers(inner: dict, layers: int) -> str:
      val = json.dumps(inner)
      for idx in range(layers - 1):
        val = json.dumps({f"wrap_{idx}": val})
      return json.dumps({"payload": val})

    def _str_layers(inner: dict, layer_count: int) -> str:
      val: object = inner
      for _ in range(layer_count):
        val = json.dumps(val)
      return json.dumps({"payload": val})

    nested_5 = _wrap_json_layers({"password": "S3CR3T_5"}, 5)
    out_5 = scrub_sensitive_text(nested_5)
    self.assertNotIn("S3CR3T_5", out_5)
    self.assertIn("[REDACTED]", out_5)
    self.assertIsInstance(json.loads(out_5), dict)

    prefix_32 = (
        " ".join(json.dumps({f"k{i}": f"v{i}"}) for i in range(32)) + " "
    )
    nested_4 = _wrap_json_layers({"password": "S3CR3T_4"}, 4)
    post_budget_4 = prefix_32 + nested_4
    out_post_4 = scrub_sensitive_text(post_budget_4)
    self.assertNotIn("S3CR3T_4", out_post_4)
    self.assertIn("[REDACTED]", out_post_4)
    self.assertTrue(out_post_4.startswith(prefix_32))
    self.assertIsInstance(json.loads(out_post_4[len(prefix_32) :]), dict)

    nested_12 = _wrap_json_layers({"password": "S3CR3T_12"}, 12)
    out_12 = scrub_sensitive_text(nested_12)
    self.assertNotIn("S3CR3T_12", out_12)
    self.assertIn("[REDACTED]", out_12)
    self.assertIsInstance(json.loads(out_12), dict)

    for layer_count, use_prefix in (
        (5, False),
        (4, True),
        (7, False),
        (8, False),
        (9, False),
        (12, False),
    ):
      with self.subTest(str_layers=layer_count, post_budget=use_prefix):
        sec = f"S3CR3T_STR_{layer_count}"
        wrapped = _str_layers({"password": sec}, layer_count)
        raw = (prefix_32 + wrapped) if use_prefix else wrapped
        out_str = scrub_sensitive_text(raw)
        self.assertNotIn(sec, out_str)
        self.assertIn("[REDACTED]", out_str)
        body = out_str[len(prefix_32) :] if use_prefix else out_str
        if use_prefix:
          self.assertTrue(out_str.startswith(prefix_32))
        self.assertIsInstance(json.loads(body), dict)

    mixed_payloads = [nested_5, post_budget_4, nested_12] * 8
    sequential_outputs = [scrub_sensitive_text(p) for p in mixed_payloads]

    def _scrub_and_read_budget(text: str) -> tuple[str, object]:
      result = scrub_sensitive_text(text)
      return result, _NESTED_JSON_BUDGET.get()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
      concurrent_results = list(
          pool.map(_scrub_and_read_budget, mixed_payloads)
      )
    self.assertEqual([r[0] for r in concurrent_results], sequential_outputs)
    self.assertTrue(all(r[1] is None for r in concurrent_results))
    self.assertIsNone(_NESTED_JSON_BUDGET.get())

    # 8. Request Cookie vs Set-Cookie, cookie-octet ')'/'\'', and open quotes.
    cookie_cases = (
        ("Cookie: sid=a; CARD_EXPIRED", "Cookie: [REDACTED]; CARD_EXPIRED"),
        (
            'Cookie: sid=a; {"error":"CARD_EXPIRED"}',
            'Cookie: [REDACTED]; {"error":"CARD_EXPIRED"}',
        ),
        (
            "Cookie: sid=a, status=CARD_EXPIRED",
            "Cookie: [REDACTED], status=CARD_EXPIRED",
        ),
        (
            "Set-Cookie: a=1; Path=/; HttpOnly; Secure; Partitioned",
            "Set-Cookie: [REDACTED]",
        ),
        ("Cookie: sid=aa)samplevalue; name=nextvalue", "Cookie: [REDACTED]"),
        ("Cookie: sid=aa'samplevalue; name=nextvalue", "Cookie: [REDACTED]"),
        ("Cookie: sid=aa)", "Cookie: [REDACTED]"),
        (
            "(Cookie: sid=a) CARD_EXPIRED",
            "(Cookie: [REDACTED]) CARD_EXPIRED",
        ),
        ('Cookie: sid="first samplevalue', "Cookie: [REDACTED]"),
        (
            'Cookie: sid="first samplevalue\nstatus=ok',
            "Cookie: [REDACTED]\nstatus=ok",
        ),
        (
            'Cookie: sid="first samplevalue CARD_EXPIRED',
            "Cookie: [REDACTED]",
        ),
        (
            'Cookie: sid="first samplevalue\nERROR: CARD_EXPIRED',
            "Cookie: [REDACTED]\nERROR: CARD_EXPIRED",
        ),
    )
    for raw, expected in cookie_cases:
      with self.subTest(cookie_case=raw):
        out = scrub_sensitive_text(raw)
        self.assertEqual(out, expected)
        self.assertNotIn("samplevalue", out)
        self.assertNotIn("nextvalue", out)

    # 9. token_count policy consistency across structured data and text.
    self.assertTrue(is_sensitive_key("token_count"))
    self.assertIn("token_count", _LLM_METRIC_COUNT_KEYS)
    self.assertNotIn("token_count", _SAFE_SMALL_COUNT_KEYS)
    self.assertTrue(all(is_sensitive_key(k) for k in _ALL_SAFE_COUNT_KEYS))

    self.assertEqual(
        scrub_sensitive_data({"token_count": 1500}), {"token_count": 1500}
    )
    for preserved in (
        "token_count=1500",
        "auth:v1:token_count: 5",
        "auth:v1.0:token_count=3",
    ):
      with self.subTest(token_count_preserved=preserved):
        self.assertEqual(scrub_sensitive_text(preserved), preserved)

    self.assertEqual(
        scrub_sensitive_data({"token_count": "samplevalue"}),
        {"token_count": "[REDACTED]"},
    )
    for raw, forbidden in (
        ('token_count="samplevalue"', "samplevalue"),
        ('{"token_count": "samplevalue"}', "samplevalue"),
        ("token_count=-1", "-1"),
        ('token_count="003"', "003"),
        ("auth:v1:token_count: S3CR3T", "S3CR3T"),
    ):
      with self.subTest(token_count_redacted=raw):
        out = scrub_sensitive_text(raw)
        self.assertNotIn(forbidden, out)
        self.assertIn("[REDACTED]", out)

    # 10. Tail-scanner bool/null JSON quoting, blank-line literals, >16KiB tails.
    tail_prefix = '{"k0": 0} ' * 33
    tail_bool_out = scrub_sensitive_text(
        tail_prefix + '{"password": true, "secret": false, "api_key": null}'
    )
    self.assertTrue(tail_bool_out.startswith(tail_prefix))
    self.assertEqual(
        json.loads(tail_bool_out[len(tail_prefix) :]),
        {
            "password": "[REDACTED]",
            "secret": "[REDACTED]",
            "api_key": "[REDACTED]",
        },
    )

    self.assertEqual(
        scrub_sensitive_text(
            "password:\n\ntrue\nsecret:\n\nfalse\napi_key:\n\nnull"
        ),
        "password:\n\n[REDACTED]\nsecret:\n\n[REDACTED]\napi_key:\n\n[REDACTED]",
    )

    tail_blank_out = scrub_sensitive_text(
        tail_prefix
        + '{"password":\n\ntrue, "secret":\n\nfalse, "api_key":\n\nnull}'
    )
    self.assertTrue(tail_blank_out.startswith(tail_prefix))
    self.assertEqual(
        json.loads(tail_blank_out[len(tail_prefix) :]),
        {
            "password": "[REDACTED]",
            "secret": "[REDACTED]",
            "api_key": "[REDACTED]",
        },
    )

    huge_val = "a" * 17000
    huge_out = scrub_sensitive_text(
        f'secret={{"k": "{huge_val}"}}\nERROR: CARD_EXPIRED'
    )
    self.assertNotIn(huge_val, huge_out)
    self.assertIn("[REDACTED]", huge_out)
    self.assertIn("ERROR: CARD_EXPIRED", huge_out)

  def test_scrubber_llm_telemetry_path_eq_tight_chains_amp_url_depth_and_oversized_spans(
      self,
  ):
    import unittest.mock  # noqa: PLC0415

    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text
    import analytics.trajectory_extractor as scrubber_mod  # noqa: PLC0415

    scrub_data = scrub_sensitive_data
    orig_scrub_at_depth = scrubber_mod._scrub_text_at_depth

    # 1. LLM token telemetry vs standalone token_count.
    telemetry_fields = (
        "prompt_token_count",
        "candidates_token_count",
        "thoughts_token_count",
        "total_token_count",
        "input_token_count",
        "output_token_count",
        "cached_content_token_count",
        "token_counts",
    )
    telemetry_obj = {f: i + 10 for i, f in enumerate(telemetry_fields)}
    telemetry_obj["token_count"] = 1500
    telemetry_obj["token_count_s"] = "ok"
    telemetry_json = json.dumps(telemetry_obj)
    telemetry_kv = (
        " ".join(f"{f}={i + 10}" for i, f in enumerate(telemetry_fields))
        + ' token_count=1500 token_count_s="ok"'
    )
    telemetry_cases = [
        ("json", telemetry_json, telemetry_json),
        ("bare_kv", telemetry_kv, telemetry_kv),
        ("tail_32", "{} " * 32 + telemetry_json, "{} " * 32 + telemetry_json),
        (
            "standalone_kv_str",
            'token_count="samplevalue"',
            'token_count="[REDACTED]"',
        ),
        ("path_leaf_num", "usage.token_count=42", "usage.token_count=42"),
        (
            "path_leaf_secret",
            "usage.token_count: S3CR3T",
            "usage.token_count: [REDACTED]",
        ),
    ]
    for label, raw, expected in telemetry_cases:
      with self.subTest(telemetry=label):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    safe_telemetry_dict = {
        "prompt_token_count": 412,
        "candidates_token_count": 100,
        "token_counts": 2,
        "token_count": 1500,
        "token_count_bad": "x",
    }
    data_cases = [
        ("safe_dict", safe_telemetry_dict, safe_telemetry_dict),
        (
            "secret_str",
            {"token_count": "samplevalue"},
            {"token_count": "[REDACTED]"},
        ),
    ]
    for label, payload, expected in data_cases:
      with self.subTest(telemetry_data=label):
        self.assertEqual(scrub_data(payload), expected)

    # 2. Scalar '=' guard on tight ':', slashed/dotted paths, Bearer=...,
    #    and container/namespace '=' delegation.
    path_eq_cases = [
        ("password:DemoCanary=17", "password:[REDACTED]"),
        ("X-Api-Key:DemoCanary=17", "X-Api-Key:[REDACTED]"),
        ("v1/password: DemoCanary=17", "v1/password: [REDACTED]"),
        ("auth/v1/password: DemoCanary=17", "auth/v1/password: [REDACTED]"),
        ("auth/password: DemoCanary=17", "auth/password: [REDACTED]"),
        ("auth/api_key: DemoCanary=17", "auth/api_key: [REDACTED]"),
        ("auth.password: DemoCanary=17", "auth.password: [REDACTED]"),
        ("authorization: Bearer=DemoCanary", "authorization: [REDACTED]"),
        ("auth: password=S", "auth: password=[REDACTED]"),
        (
            'auth/v1:password="SampleMarker"',
            'auth/v1:password="[REDACTED]"',
        ),
        ("credentials: api_key=S", "credentials: api_key=[REDACTED]"),
        ("secret_config: password=S", "secret_config: password=[REDACTED]"),
        (
            "db_password:myService:password=S3CR3T",
            "db_password:myService:password=[REDACTED]",
        ),
    ]
    for raw, expected in path_eq_cases:
      with self.subTest(path_eq=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 3. Compound and multi-hop tight colon-leaf adoption parity.
    tight_chain_positives = [
        ("secret_config:api_key: SampleMarker", "secret_config:api_key:"),
        ('secret_store:api_key: r"SampleMarker"', "secret_store:api_key:"),
        ('secret_config:api_key:r"SampleMarker"', "secret_config:api_key:"),
        (
            'secret_config:sub:api_key:"SampleMarker"',
            "secret_config:sub:api_key:",
        ),
        ('user_secret:api_key:"SampleMarker"', "user_secret:api_key:"),
        ('api_token:password:"SampleMarker"', "api_token:password:"),
    ]
    for raw, prefix in tight_chain_positives:
      with self.subTest(tight_chain_pos=raw):
        out = scrub_sensitive_text(raw)
        self.assertTrue(out.startswith(prefix), out)
        self.assertNotIn("SampleMarker", out)
        self.assertIn("[REDACTED]", out)

    tight_chain_negatives = [
        ("password: hunter2: status: ok", "password: [REDACTED] status: ok"),
        ("auth:OPENSESAME/2:status=ok", "auth:[REDACTED]"),
        (
            'auth:OPENSESAME/2: "password": "S"',
            'auth:[REDACTED] "password": "[REDACTED]"',
        ),
        (
            "db_password: Env: CARD_EXPIRED",
            "db_password: [REDACTED] CARD_EXPIRED",
        ),
        ('password:my_secret:"x"', 'password:[REDACTED]"x"'),
    ]
    for raw, expected in tight_chain_negatives:
      with self.subTest(tight_chain_neg=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 4. Single-label URL host across '&' and existing '&' userinfo parity.
    amp_url_cases = [
        (
            "url=postgresql://svc:fixture@db"
            "&password=before@DemoCanary&status=CARD_EXPIRED",
            "url=postgresql://svc:[REDACTED]@db"
            "&password=[REDACTED]&status=CARD_EXPIRED",
        ),
        (
            "http://localhost:1234&SampleMarker@example.test",
            "http://localhost:[REDACTED]@example.test",
        ),
        (
            "https://token:SampleMarker&part=v@example.test/repo",
            "https://token:[REDACTED]@example.test/repo",
        ),
    ]
    for raw, expected in amp_url_cases:
      with self.subTest(amp_url=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 5. Linear O(d) nested JSON call count, flat \u/\" exemption,
    #    and depth-8/9 unescaped-inner probes.
    with unittest.mock.patch.object(
        scrubber_mod, "_scrub_text_at_depth", wraps=orig_scrub_at_depth
    ) as patched:
      for d in range(1, 11):
        payload_str = json.dumps(
            {"password": "S3CR3T_VAL", "status": "CARD_EXPIRED"}
        )
        plain_obj = {"password": "S3CR3T_VAL", "status": "CARD_EXPIRED"}
        for _ in range(d):
          payload_str = json.dumps({"k": payload_str})
          plain_obj = {"k": plain_obj}
        for kind, raw in (
            ("str", payload_str),
            ("dict", json.dumps(plain_obj)),
        ):
          with self.subTest(nested_json_depth=d, kind=kind):
            patched.reset_mock()
            out = scrub_sensitive_text(raw)
            self.assertLessEqual(patched.call_count, 3 * d)
            self.assertNotIn("S3CR3T_VAL", out)
            self.assertIn("[REDACTED]", out)
            self.assertIn("CARD_EXPIRED", out)

      branch_items = [
          json.dumps(
              {"password": f"S3CR3T_BR{i}"}
              if i % 2
              else {"api_key": f"S3CR3T_BR{i}"}
          )
          for i in range(1, 13)
      ]
      branch_raw = json.dumps(branch_items)
      self.assertLess(len(branch_raw), 16384)
      with self.subTest(branch_bomb="array_12"):
        patched.reset_mock()
        branch_out = scrub_sensitive_text(branch_raw)
        self.assertLessEqual(patched.call_count, 260)
        for i in range(1, 13):
          self.assertNotIn(f"S3CR3T_BR{i}", branch_out)
        self.assertIn("[REDACTED]", branch_out)

      wrapped = json.dumps(
          {
              "password": "S3CR3T_W1",
              "api_key": "S3CR3T_W2",
          }
      )
      for i in range(10):
        wrapped = json.dumps({f"w_{i}": wrapped})
      self.assertGreaterEqual(len(wrapped), 4075)
      self.assertLess(len(wrapped), 16384)
      with self.subTest(branch_bomb="wrapped_10"):
        patched.reset_mock()
        wrapped_out = scrub_sensitive_text(wrapped)
        self.assertLessEqual(patched.call_count, 260)
        self.assertNotIn("S3CR3T_W1", wrapped_out)
        self.assertNotIn("S3CR3T_W2", wrapped_out)
        self.assertIn("[REDACTED]", wrapped_out)

    benign_row = '{"ok": "a\\u0020b"}'
    benign_tail = (
        '{"ok": "a\\u0020b", "url": "a\\u0026b", '
        '"msg": "err: \\"CARD_EXPIRED\\""}'
    )
    rows_text = "\n".join([benign_row] * 260 + [benign_tail])
    rows_out = scrub_sensitive_text(rows_text)
    self.assertNotIn("[REDACTED]", rows_out)
    self.assertEqual(rows_out, rows_text)

    def _dumps_n(val, n):
      for _ in range(n):
        val = json.dumps(val)
      return val

    wrap_val = 'msg="password=DemoCanary123" ok="CARD_EXPIRED"'
    for _ in range(8):
      wrap_val = f"wrap={json.dumps(wrap_val)}"

    depth_probes = [
        ("n8", _dumps_n('{"note": "password=S3CR3T_N8"}', 8), "S3CR3T_N8", ""),
        ("dq8", _dumps_n('foo="password=S3CR3T_DQ8"', 8), "S3CR3T_DQ8", ""),
        ("sq8", _dumps_n("foo='password=S3CR3T_SQ8'", 8), "S3CR3T_SQ8", ""),
        ("b9", _dumps_n("password=S3CR3T_B9", 9), "S3CR3T_B9", ""),
        (
            "ps9",
            json.dumps({"payload": _dumps_n("foo='password=S3CR3T_PS9'", 9)}),
            "S3CR3T_PS9",
            "",
        ),
        ("wrap8", wrap_val, "DemoCanary123", "CARD_EXPIRED"),
    ]
    for label, raw, secret, keep in depth_probes:
      with self.subTest(depth_probe=label):
        out = scrub_sensitive_text(raw)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", out)
        if keep:
          self.assertIn(keep, out)

    direct_d8 = orig_scrub_at_depth(
        '{"msg": "password=DemoCanary123"}', _depth=8
    )
    self.assertNotIn("DemoCanary123", direct_d8)
    self.assertIn("[REDACTED]", direct_d8)

    # 6. Parenthesized Cookie header and semicolon boundaries.
    cookie_cases = [
        (
            "(Cookie: sid=a); status=CARD_EXPIRED",
            "(Cookie: [REDACTED]); status=CARD_EXPIRED",
        ),
        (
            "(Cookie: sid=a) ; status=CARD_EXPIRED",
            "(Cookie: [REDACTED]) ; status=CARD_EXPIRED",
        ),
        (
            "Cookie: sid=aa)samplevalue; name=nextvalue",
            "Cookie: [REDACTED]",
        ),
    ]
    for raw, expected in cookie_cases:
      with self.subTest(cookie=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    # 7. Over-16-KiB r"..." and inline/JSON containers.
    huge = "x" * 17000
    oversized_cases = [
        (
            "raw_str",
            f'password=r"{huge}"\nERROR: CARD_EXPIRED',
            "password=[REDACTED]\nERROR: CARD_EXPIRED",
            False,
        ),
        (
            "inline_container",
            f'secret={{"a":"{huge}"}} CARD_EXPIRED',
            "secret=[REDACTED] CARD_EXPIRED",
            False,
        ),
        (
            "json_container",
            f'{{"secret": {{"a": "{huge}"}}, "status": "CARD_EXPIRED"}}',
            '{"secret":"[REDACTED]","status":"CARD_EXPIRED"}',
            True,
        ),
        (
            "json_container_fallback",
            f'{{"secret": {{"a": "{"x" * 140_000}"}}, "status": "CARD_EXPIRED"}}',
            '{"secret": "[REDACTED]", "status": "CARD_EXPIRED"}',
            True,
        ),
    ]
    for label, raw, expected, parse_json in oversized_cases:
      with self.subTest(oversized=label):
        out = scrub_sensitive_text(raw)
        self.assertEqual(out, expected)
        if parse_json:
          self.assertEqual(
              json.loads(out),
              {"secret": "[REDACTED]", "status": "CARD_EXPIRED"},
          )

  def test_scrubber_json_keys_dups_deep_arrays_and_colon_leaves(self) -> None:
    import json  # noqa: PLC0415

    from analytics.trajectory_extractor import _scrub_text_at_depth  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data
    from analytics.trajectory_extractor import scrub_sensitive_text

    # 1. Embedded JSON object keys and duplicate JSON object keys.
    ghp_tok = "ghp_" + "0123456789abcdef0123456789abcdef0123"
    oauth_tok = "ya29" + ".a0AfH6SMBx_123456"
    json_key_and_dup_cases = (
        ('{"url=https://user:S3CR3T@x.com": "ok"}', "S3CR3T", "ok"),
        (f'{{"{ghp_tok}": "ok"}}', "ghp_", "ok"),
        (f'{{"Bearer {oauth_tok}": "ok"}}', "ya29.", "ok"),
        ('[{"password=S3CR3T": "v"}]', "S3CR3T", "password=[REDACTED]"),
        ('{"nested": {"Bearer S3CR3T": "v"}}', "S3CR3T", "v"),
        ('{"a": "password=S3CR3T", "a": "ok"}', "S3CR3T", "ok"),
        (f'{{"a": "Bearer {oauth_tok}", "a": "ok"}}', "ya29.", "ok"),
        ('{"a": "Bearer S3CR3T_TOK", "a": "ok"}', "S3CR3T", "ok"),
        ('outer {"x": {"a": "password=S3CR3T", "a": "ok"}}', "S3CR3T", "ok"),
        (
            'log="{\\"a\\": \\"password=S3CR3T\\", \\"a\\": \\"ok\\"}"',
            "S3CR3T",
            "ok",
        ),
    )
    for raw, secret, keep in json_key_and_dup_cases:
      with self.subTest(json_case=raw):
        out = scrub_sensitive_text(raw)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", out)
        self.assertIn(keep, out)

    with self.subTest(json_case="normal_headers_preserved"):
      self.assertEqual(
          scrub_sensitive_text(
              '{"content-type": "application/json; charset=utf-8",'
              ' "token": "SECRET"}'
          ),
          '{"content-type":"application/json; charset=utf-8",'
          '"token":"[REDACTED]"}',
      )

    # 2. Deep unescaped fallback across depths 8..40.
    for d in (8, 11, 12, 20, 32, 36, 40):
      with self.subTest(depth=d):
        self.assertEqual(
            _scrub_text_at_depth("foo='password=S3CR3T_DD'", _depth=d),
            "foo='password=[REDACTED]'",
        )
        deep_json = _scrub_text_at_depth(
            '{"m": "foo=\'password=S3CR3T_DD\'"}', _depth=d
        )
        self.assertNotIn("S3CR3T_DD", deep_json)
        self.assertIn("[REDACTED]", deep_json)
        self.assertEqual(
            _scrub_text_at_depth(
                'log="{\\"password\\": \\"S3CR3T_DD\\"}"', _depth=d
            ),
            'log="[REDACTED]"',
        )

    # 3. Large > 16 KiB 300-item JSON string arrays.
    large_arrays = (
        (
            "nested_json_strings",
            json.dumps(
                [
                    json.dumps(
                        {
                            "password": f"S3CR3T_{i}",
                            "status": "CARD_EXPIRED",
                            "pad": "x" * 20,
                        }
                    )
                    for i in range(300)
                ]
            ),
        ),
        (
            "escaped_log_strings",
            json.dumps(
                [
                    (
                        f'log="password=\\"S3CR3T_{i}\\"'
                        ' status=\\"CARD_EXPIRED\\" ' + ("x" * 15) + '"'
                    )
                    for i in range(300)
                ]
            ),
        ),
    )
    for label, payload in large_arrays:
      with self.subTest(large_array=label):
        self.assertGreater(len(payload), 16384)
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertEqual(out.count("CARD_EXPIRED"), 300)
        self.assertNotIn("S3CR3T_", out)
        self.assertLess(elapsed, 2.5)  # generous CI ceiling

    # 4. Scalar-credential colon shielding, multi-hop colon leaves,
    #    dotted trailing-host URL &, and non-sensitive token_count prefixes.
    exact_cases = (
        ("svc:password: DemoCanary=17", "svc:password: [REDACTED]"),
        ("prod:api_key: DemoCanary=17", "prod:api_key: [REDACTED]"),
        ("env:secret: DemoCanary=17", "env:secret: [REDACTED]"),
        ("app:secret_key: DemoCanary=17", "app:secret_key: [REDACTED]"),
        ("auth: MyVal1=SampleMarker", "auth: MyVal1=[REDACTED]"),
        ("credentials: api_key=S", "credentials: api_key=[REDACTED]"),
        (
            "secret_config: password=S",
            "secret_config: password=[REDACTED]",
        ),
        ("password:foo:bar=S3CR3T", "password:foo:bar=[REDACTED]"),
        (
            "db_password:myService:password=S3CR3T",
            "db_password:myService:password=[REDACTED]",
        ),
        ("secret:key_file=abc123", "secret:[REDACTED]"),
        ('secret:secret="SampleMarker"', 'secret:secret="[REDACTED]"'),
        (
            "secret_config:sub:api_key: SampleMarker",
            "secret_config:sub:api_key: [REDACTED]",
        ),
        (
            "auth_config:sub:api_key: SampleMarker",
            "auth_config:sub:api_key: [REDACTED]",
        ),
        (
            "user_secret:api_key: SampleMarker",
            "user_secret:api_key: [REDACTED]",
        ),
        (
            "api_token:password: SampleMarker",
            "api_token:password: [REDACTED]",
        ),
        (
            "password: hunter2: status: ok",
            "password: [REDACTED] status: ok",
        ),
        ('password:my_secret:"x"', 'password:[REDACTED]"x"'),
        ("auth:OPENSESAME/2:status=ok", "auth:[REDACTED]"),
        (
            'auth:OPENSESAME/2: "password": "S"',
            'auth:[REDACTED] "password": "[REDACTED]"',
        ),
        (
            "db_password: Env: CARD_EXPIRED",
            "db_password: [REDACTED] CARD_EXPIRED",
        ),
        (
            "url=postgresql://svc:fixture@db&password=before@DemoCanary.com",
            "url=postgresql://svc:[REDACTED]@db&password=[REDACTED]",
        ),
        (
            "url=postgresql://svc:fixture@db&password=before@DemoCanary.com"
            " trailing",
            "url=postgresql://svc:[REDACTED]@db&password=[REDACTED] trailing",
        ),
        (
            "https://user:p@ss&token=S3CR3T@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "https://user:p@ss&email=x@example.test/repo",
            "https://user:[REDACTED]@example.test/repo",
        ),
        (
            "http://localhost:1234&SampleMarker@example.test",
            "http://localhost:[REDACTED]@example.test",
        ),
        ("step1.token_count=1500", "step1.token_count=1500"),
        ("agent_step.token_count=1500", "agent_step.token_count=1500"),
        ("trace.token_count=1500", "trace.token_count=1500"),
        ("stats.token_count=1500", "stats.token_count=1500"),
        ("foo.token_count=1500", "foo.token_count=1500"),
        ("usage.token_count=1500", "usage.token_count=1500"),
        ("auth:hunter2:token_count: 5", "auth:[REDACTED] 5"),
        ("usage.token_count: S3CR3T", "usage.token_count: [REDACTED]"),
    )
    for raw, expected in exact_cases:
      with self.subTest(exact=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    with self.subTest(structured="token_count"):
      self.assertEqual(
          scrub_sensitive_data(
              {"step1.token_count": 1500, "password.token_count": 1500}
          ),
          {"step1.token_count": 1500, "password.token_count": "[REDACTED]"},
      )

    # 5. Over-16-KiB and over-128-KiB plain and escaped quoted values.
    big = "a" * 17000
    huge_big = "a" * 140_000
    for label, raw, expected in (
        (
            "json_plain",
            f'{{"secret": "{big}", "status": "CARD_EXPIRED"}}',
            '{"secret":"[REDACTED]","status":"CARD_EXPIRED"}',
        ),
        (
            "json_plain_fallback",
            f'{{"secret": "{huge_big}", "status": "CARD_EXPIRED"}}',
            '{"secret": "[REDACTED]", "status": "CARD_EXPIRED"}',
        ),
        (
            "plain_quoted",
            f'secret="{big}" CARD_EXPIRED',
            'secret="[REDACTED]" CARD_EXPIRED',
        ),
    ):
      with self.subTest(big_value=label):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    with self.subTest(big_value="escaped_json"):
      escaped_big = scrub_sensitive_text(
          f'{{"log": "password=\\"{big}\\" status=CARD_EXPIRED"}}'
      )
      self.assertIn("CARD_EXPIRED", escaped_big)
      self.assertNotIn(big, escaped_big)
      self.assertIn("[REDACTED]", escaped_big)

  def test_scrubber_key_collisions_data_keys_unknown_colon_and_depth1_arrays(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    # 1. Colliding redacted JSON object keys.
    for label, raw, keep, redact in (
        (
            "url_creds_dumps",
            json.dumps(
                {
                    "https://user:sec1@example.com": "CARD_EXPIRED",
                    "https://user:sec2@example.com": "ok",
                }
            ),
            ("CARD_EXPIRED", "ok"),
            ("sec1", "sec2"),
        ),
        (
            "url_creds_path",
            '{"https://u:sec1@example.com/a": "CARD_EXPIRED", '
            '"https://u:sec2@example.com/a": "ok"}',
            ("CARD_EXPIRED", "ok"),
            ("sec1", "sec2"),
        ),
        (
            "token_parens",
            '{"req (token=sec1) status": {"code": "CARD_EXPIRED"}, '
            '"req (token=sec2) status": {"code": "OK"}}',
            ("CARD_EXPIRED", "OK"),
            ("sec1", "sec2"),
        ),
        (
            "oauth_keys",
            json.dumps(
                {
                    "ya29" + ".S3CR3T_A": "DEADLINE_EXCEEDED",
                    "ya29" + ".S3CR3T_B": "CARD_EXPIRED",
                }
            ),
            ("DEADLINE_EXCEEDED", "CARD_EXPIRED"),
            ("S3CR3T_",),
        ),
        (
            "unicode_escape_key",
            '{"\\u0070assword=sec1": "CARD_EXPIRED", "password=sec2": "ok"}',
            (),
            ("sec1", "sec2"),
        ),
        (
            "nested_outer_key",
            '{"outer": {"https://u:sec1@x.com": "CARD_EXPIRED", '
            '"https://u:sec2@x.com": "ok"}, "password": "TopSecret99"}',
            ("CARD_EXPIRED",),
            ("sec1", "sec2", "TopSecret99"),
        ),
    ):
      with self.subTest(colliding_json_key=label):
        out = scrub_sensitive_text(raw)
        for token in keep:
          self.assertIn(token, out)
        for secret in redact:
          self.assertNotIn(secret, out)

    # 2. Secret-bearing Mapping keys and collision disambiguation.
    benign_mapping = {
        "content-type": "application/json; charset=utf-8",
        "Bearer": "ok",
    }
    for label, payload, expected in (
        (
            "url_key",
            {"https://u:Hunter22@db.internal": "ok"},
            {"https://u:[REDACTED]@db.internal": "ok"},
        ),
        (
            "ghp_key",
            {"ghp_" + "0123456789abcdef0123456789abcdef0123": "ok"},
            {"[REDACTED]": "ok"},
        ),
        ("benign_keys", benign_mapping, benign_mapping),
    ):
      with self.subTest(data_key=label):
        self.assertEqual(scrub_sensitive_data(payload), expected)

    with self.subTest(data_key="colliding_mapping_keys"):
      out_map = scrub_sensitive_data(
          {
              "https://u:sec1@x.com": "CARD_EXPIRED",
              "https://u:sec2@x.com": "ok",
          }
      )
      self.assertEqual(len(out_map), 2)
      self.assertEqual(set(out_map.values()), {"CARD_EXPIRED", "ok"})
      dumped = json.dumps(out_map)
      self.assertNotIn("sec1", dumped)
      self.assertNotIn("sec2", dumped)

    # 3. Unknown-namespace multi-hop unquoted colon chains.
    for raw, expected in (
        (
            "auth.password:custom_ns:api_key: SampleMarker",
            "auth.password:custom_ns:api_key: [REDACTED]",
        ),
        (
            "auth.password:custom_ns:token: SampleMarker",
            "auth.password:custom_ns:token: [REDACTED]",
        ),
        (
            "api_secret:custom_ns:token: SampleMarker",
            "api_secret:custom_ns:token: [REDACTED]",
        ),
        (
            "password:custom_ns:api_key: SampleMarker",
            "password:custom_ns:api_key: [REDACTED]",
        ),
        (
            "secret:custom_ns:password: SampleMarker status=CARD_EXPIRED",
            "secret:custom_ns:password: [REDACTED] status=CARD_EXPIRED",
        ),
        (
            "api_secret:v1:token: SampleMarker",
            "api_secret:v1:token: [REDACTED]",
        ),
        ("token:abc:def:api_key: x1", "token:[REDACTED] x1"),
    ):
      with self.subTest(colon_chain=raw):
        self.assertEqual(scrub_sensitive_text(raw), expected)

    for raw in (
        "auth_config:custom_ns:api_key: Env: CARD_EXPIRED",
        "auth.password:custom_ns:api_key: CARD_EXPIRED",
    ):
      with self.subTest(colon_chain_preserve=raw):
        out = scrub_sensitive_text(raw)
        self.assertIn("CARD_EXPIRED", out)
        self.assertIn("[REDACTED]", out)

    # 4. Wrapped large 300-item arrays, caps, and linear nesting cost.
    inner_300 = [
        json.dumps(
            {"status": "CARD_EXPIRED", "msg": f"item_{i}", "pad": "x" * 20}
        )
        for i in range(300)
    ]
    inner_300_sec = [
        json.dumps(
            {"status": "CARD_EXPIRED", "password": f"Sec_{i}", "pad": "x" * 20}
        )
        for i in range(300)
    ]
    for label, payload in (
        ("wrapper_dict", json.dumps({"wrapper": json.dumps(inner_300)})),
        ("log_str", "log=" + json.dumps(json.dumps(inner_300))),
        (
            "depth2_wrap",
            json.dumps({"a": json.dumps({"b": json.dumps(inner_300)})}),
        ),
        (
            "wrapper_with_secrets",
            json.dumps({"wrapper": json.dumps(inner_300_sec)}),
        ),
    ):
      with self.subTest(wrapped_array=label):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertEqual(out.count("CARD_EXPIRED"), 300)
        self.assertNotIn("Sec_", out)
        self.assertLess(elapsed, 2.5)

    nested_300 = [
        json.dumps({"m": json.dumps(json.dumps({"password": f"Sec_{i}"}))})
        for i in range(300)
    ]
    flat_2500 = [json.dumps({"password": f"Sec_{i}"}) for i in range(2500)]
    for label, items, limit_s in (
        ("nested_300_cap", nested_300, 2.5),
        ("flat_2500_cap", flat_2500, 2.5),
    ):
      with self.subTest(adversarial_cap=label):
        payload = json.dumps({"wrapper": json.dumps(items)})
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertNotIn("Sec_", out)
        self.assertLess(elapsed, limit_s)

    scrubber_mod = sys.modules[scrub_sensitive_text.__module__]
    orig_scrub = scrubber_mod.__dict__["_scrub_text_at_depth"]
    nested = "ok"
    for depth in range(1, 13):
      nested = json.dumps([nested])
      with self.subTest(linear_nesting_depth=depth):
        with mock.patch.object(
            scrubber_mod, "_scrub_text_at_depth", side_effect=orig_scrub
        ) as spy:
          scrub_sensitive_text(nested)
        self.assertGreater(spy.call_count, 0)
        self.assertLessEqual(spy.call_count, 3 * depth)

  def test_scrubber_escaped_flat_budget_json_numbers_and_sens_hops(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    escape_templates = (
        ("nl", "line1\nline2_{}"),
        ("tab", "col1\tcol2_{}"),
        ("dq", 'say "hi"_{}'),
        ("win", "C:\\app\\pay.py:{} C:\\Users\\app\\C:\\users\\app"),
        ("unicode", "café_☕_{}"),
    )
    for esc_name, tmpl in escape_templates:
      items = [
          json.dumps(
              {"status": "CARD_EXPIRED", "msg": tmpl.format(i)},
              ensure_ascii=True,
          )
          for i in range(300)
      ]
      wrappers = (
          ("wrapper_dict", json.dumps({"wrapper": json.dumps(items)})),
          (
              "depth2_wrap",
              json.dumps({"a": json.dumps({"b": json.dumps(items)})}),
          ),
          ("ndjson", json.dumps({"wrapper": "\n".join(items)})),
      )
      for wrap_name, payload in wrappers:
        with self.subTest(escape=esc_name, wrapper=wrap_name):
          self.assertEqual(
              scrub_sensitive_text(payload).count("CARD_EXPIRED"), 300
          )

    tail_err = "err=" + json.dumps(
        json.dumps({"status": "CARD_EXPIRED", "msg": "x\ny"})
    )
    sibling_cases = (
        (
            "wrapped",
            json.dumps(
                {
                    "wrapper": json.dumps(
                        {
                            "items": [
                                json.dumps({"msg": f"x\ny_{i}"})
                                for i in range(300)
                            ],
                            "last_error": tail_err,
                        }
                    )
                }
            ),
        ),
        (
            "unwrapped",
            json.dumps(
                {
                    "items": json.dumps(
                        [json.dumps({"msg": f"a\nb_{i}"}) for i in range(300)]
                    ),
                    "last_error": tail_err,
                }
            ),
        ),
    )
    for label, payload in sibling_cases:
      with self.subTest(sibling_starvation=label):
        self.assertIn("CARD_EXPIRED", scrub_sensitive_text(payload))

    d2_esc_sec = json.dumps(
        {
            "wrapper": json.dumps(
                [
                    json.dumps({"m": json.dumps({"password": f"Sec_{i}"})})
                    for i in range(300)
                ]
            )
        }
    )
    self.assertNotIn("Sec_", scrub_sensitive_text(d2_esc_sec))

    raw = (
        '{"a": {"https://u:sec1@x.com": "v1", "https://u:sec2@x.com": "v2"}, '
        '"token_count": 5, "password_count": 500000, '
        '"password": 493826, "api_key": -12.34e5}'
    )
    out = scrub_sensitive_text(raw)
    for kept in ("v1", "v2"):
      self.assertIn(kept, out)
    for leaked in ("sec1", "sec2", "500000", "493826", "-12.34e5"):
      self.assertNotIn(leaked, out)
    parsed = json.loads(out)
    self.assertEqual(parsed["token_count"], 5)
    for key in ("password_count", "password", "api_key"):
      self.assertEqual(parsed[key], "[REDACTED]")

    colon_cases = (
        (
            "auth.password:custom_ns:secret:api_key: SampleMarker",
            "auth.password:custom_ns:secret:api_key: [REDACTED]",
        ),
        (
            "auth.password:custom_ns:secret_config:api_key: SampleMarker",
            "auth.password:custom_ns:secret_config:api_key: [REDACTED]",
        ),
        (
            "api_secret:ns1:ns2:token: SampleMarker",
            "api_secret:[REDACTED] SampleMarker",
        ),
        (
            "auth.password:v1:secret:api_key: SampleMarker",
            "auth.password:v1:secret:api_key: [REDACTED]",
        ),
        (
            "auth.password:custom_ns:v1:api_key: SampleMarker",
            "auth.password:custom_ns:v1:api_key: [REDACTED]",
        ),
        ("token:abc:def:api_key: x1", "token:[REDACTED] x1"),
    )
    for src, expected in colon_cases:
      with self.subTest(colon_hop=src):
        self.assertEqual(scrub_sensitive_text(src), expected)

  def test_scrubber_cookie_pem_fallback_dup_json_and_count_policy(
      self,
  ) -> None:
    from analytics.index_and_search import _scrub_error_summary  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_data  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text

    # 1. Request Cookie commas, mid-header diagnostics, and Set-Cookie flags.
    cookie_cases = (
        (
            "Cookie: locale=en, sessionid=DemoSessionValue",
            "Cookie: [REDACTED]",
        ),
        (
            "Cookie: locale=en,sessionid=DemoSessionValue",
            "Cookie: [REDACTED]",
        ),
        (
            "Cookie: sid=FirstCanary; CARD_EXPIRED; other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
        ),
        (
            "Cookie: sid=FirstCanary, status=CARD_EXPIRED, other=SecondCanary",
            "Cookie: [REDACTED], status=CARD_EXPIRED, [REDACTED]",
        ),
        (
            "Cookie: sid=a; CARD_EXPIRED",
            "Cookie: [REDACTED]; CARD_EXPIRED",
        ),
        (
            'Cookie: sid=a; {"error":"CARD_EXPIRED"}',
            'Cookie: [REDACTED]; {"error":"CARD_EXPIRED"}',
        ),
        (
            "Cookie: sid=a, status=CARD_EXPIRED",
            "Cookie: [REDACTED], status=CARD_EXPIRED",
        ),
        (
            "Set-Cookie: sid=FirstCanary; Discard, other=SecondCanary",
            "Set-Cookie: [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; SameParty; CustomExtFlag,"
            " other=SecondCanary",
            "Set-Cookie: [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; Discard; CARD_EXPIRED",
            "Set-Cookie: [REDACTED]; CARD_EXPIRED",
        ),
    )
    for raw, expected in cookie_cases:
      with self.subTest(cookie_header=raw):
        out = scrub_sensitive_text(raw)
        self.assertEqual(out, expected)
        for leak in ("DemoSessionValue", "FirstCanary", "SecondCanary"):
          self.assertNotIn(leak, out)
    summary_cookie = _scrub_error_summary(
        "Cookie: locale=en, sessionid=DemoSessionValue"
    )
    self.assertEqual(summary_cookie, "Cookie: [REDACTED]")
    self.assertNotIn("DemoSessionValue", summary_cookie)

    # 2. Line-split PEM private keys in JSON arrays/sequences and >16KiB tails.
    pem_obj = {
        "stdout_lines": [
            "-----BEGIN PRIVATE KEY-----",
            "dGVzdHRlc3R0ZXN0",
            "-----END PRIVATE KEY-----",
        ],
        "status": "CARD_EXPIRED",
    }
    self.assertEqual(
        scrub_sensitive_data(pem_obj),
        {"stdout_lines": ["[REDACTED]"], "status": "CARD_EXPIRED"},
    )
    pem_json_raw = json.dumps(pem_obj)
    for label, fn in (
        ("text", scrub_sensitive_text),
        ("summary", _scrub_error_summary),
    ):
      with self.subTest(pem_entry=label):
        pem_out = fn(pem_json_raw)
        self.assertNotIn("dGVzdHRlc3R0ZXN0", pem_out)
        self.assertIn("CARD_EXPIRED", pem_out)
        self.assertEqual(
            json.loads(pem_out),
            {"stdout_lines": ["[REDACTED]"], "status": "CARD_EXPIRED"},
        )

    pem_pfx_sfx = [
        "pfx -----BEGIN RSA PRIVATE KEY-----",
        "Proc-Type: 4,ENCRYPTED",
        "dGVzdHRlc3R0ZXN0",
        "-----END RSA PRIVATE KEY----- sfx",
    ]
    self.assertEqual(scrub_sensitive_data(pem_pfx_sfx), ["pfx [REDACTED] sfx"])
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps(pem_pfx_sfx))),
        ["pfx [REDACTED] sfx"],
    )

    pem_truncated = [
        "-----BEGIN PRIVATE KEY-----",
        "Proc-Type: 4,ENCRYPTED",
        "DEK-Info: AES-128-CBC,123",
        "",
        "dGVzdHRlc3R0ZXN0",
        "ERROR: CARD_EXPIRED",
    ]
    self.assertEqual(
        scrub_sensitive_data(pem_truncated),
        ["[REDACTED]", "ERROR: CARD_EXPIRED"],
    )
    pem_trunc_text = scrub_sensitive_text(json.dumps(pem_truncated))
    self.assertNotIn("dGVzdHRlc3R0ZXN0", pem_trunc_text)
    self.assertEqual(
        json.loads(pem_trunc_text), ["[REDACTED]", "ERROR: CARD_EXPIRED"]
    )

    pad_rows = [f"log_row_{i:04d}_" + ("x" * 60) for i in range(250)]
    big_pem_raw = json.dumps(
        {
            "stdout_lines": [
                *pad_rows,
                "-----BEGIN PRIVATE KEY-----",
                "dGVzdHRlc3R0ZXN0",
                "-----END PRIVATE KEY-----",
            ],
            "status": "CARD_EXPIRED",
        }
    )
    self.assertGreater(len(big_pem_raw), 16384)
    big_pem_out = scrub_sensitive_text(big_pem_raw)
    self.assertNotIn("dGVzdHRlc3R0ZXN0", big_pem_out)
    self.assertIn("CARD_EXPIRED", big_pem_out)
    big_pem_parsed = json.loads(big_pem_out)
    self.assertEqual(big_pem_parsed["status"], "CARD_EXPIRED")
    self.assertEqual(big_pem_parsed["stdout_lines"][-1], "[REDACTED]")

    big_trunc_raw = json.dumps(
        [
            *pad_rows,
            "-----BEGIN PRIVATE KEY-----",
            "Proc-Type: 4,ENCRYPTED",
            "dGVzdHRlc3R0ZXN0",
            "ERROR: CARD_EXPIRED",
        ]
    )
    self.assertGreater(len(big_trunc_raw), 16384)
    big_trunc_out = scrub_sensitive_text(big_trunc_raw)
    self.assertNotIn("dGVzdHRlc3R0ZXN0", big_trunc_out)
    self.assertIn("ERROR: CARD_EXPIRED", big_trunc_out)
    big_trunc_parsed = json.loads(big_trunc_out)
    self.assertEqual(big_trunc_parsed[-1], "ERROR: CARD_EXPIRED")
    self.assertEqual(big_trunc_parsed[-2], "[REDACTED]")

    # 3. Large >512KiB & >2,048-record preservation plus fail-closed checks.
    big_log_lines = [
        f"line_{i:04d} key=val_{i:04d} detail=ok_padding_segment_0123456789"
        for i in range(9000)
    ]
    big_log_lines[4500] = "line_4500 key=val_4500 secret=LeakBigLog"
    big_log_lines.append("ERROR: CARD_EXPIRED")
    big_log_raw = json.dumps(
        {"log": "\n".join(big_log_lines), "status": "CARD_EXPIRED"}
    )
    self.assertGreater(len(big_log_raw), 512 * 1024)
    big_log_out = scrub_sensitive_text(big_log_raw)
    self.assertNotIn("LeakBigLog", big_log_out)
    self.assertIn("ERROR: CARD_EXPIRED", big_log_out)
    self.assertIn('"status": "CARD_EXPIRED"', big_log_out)

    big_records = [
        {
            "status": "CARD_EXPIRED",
            "password": f"SecBig_{i}",
            "pad": "x" * 64,
        }
        for i in range(4500)
    ]
    big_wrap_raw = json.dumps({"wrapper": json.dumps({"records": big_records})})
    self.assertGreater(len(big_wrap_raw), 512 * 1024)
    big_wrap_out = scrub_sensitive_text(big_wrap_raw)
    self.assertNotIn("SecBig_", big_wrap_out)
    self.assertEqual(big_wrap_out.count("CARD_EXPIRED"), 4500)
    big_wrap_inner = json.loads(json.loads(big_wrap_out)["wrapper"])
    self.assertEqual(len(big_wrap_inner["records"]), 4500)

    rec_2500_benign = json.dumps(
        {
            "wrapper": json.dumps(
                [
                    json.dumps({"status": "CARD_EXPIRED", "msg": f"r_{i}"})
                    for i in range(2500)
                ]
            )
        }
    )
    self.assertEqual(
        scrub_sensitive_text(rec_2500_benign).count("CARD_EXPIRED"), 2500
    )

    rec_2500_sec = json.dumps(
        {
            "wrapper": json.dumps(
                [
                    json.dumps(
                        {
                            "status": "CARD_EXPIRED",
                            "password": f"Sec_{i}",
                            "msg": f"r_{i}",
                        }
                    )
                    for i in range(2500)
                ]
            )
        }
    )
    out_2500_sec = scrub_sensitive_text(rec_2500_sec)
    self.assertNotIn("Sec_", out_2500_sec)
    self.assertEqual(out_2500_sec.count("CARD_EXPIRED"), 2500)

    adv_multi_raw = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "inner": json.dumps(
                        {
                            "pad": "a" * (530 * 1024),
                            "password": "SecretMultiLayer512",
                        }
                    )
                }
            )
        }
    )
    self.assertGreater(len(adv_multi_raw), 512 * 1024)
    adv_multi_out = scrub_sensitive_text(adv_multi_raw)
    self.assertNotIn("SecretMultiLayer512", adv_multi_out)
    self.assertIn("[REDACTED]", adv_multi_out)

    adv_obf_inner = (
        '{"pad": "'
        + ("a" * (530 * 1024))
        + '", "msg": "\\u0070assword=SecretObf"}'
    )
    adv_obf_raw = json.dumps({"wrapper": adv_obf_inner})
    self.assertGreater(len(adv_obf_raw), 512 * 1024)
    adv_obf_out = scrub_sensitive_text(adv_obf_raw)
    self.assertNotIn("SecretObf", adv_obf_out)
    self.assertIn("[REDACTED]", adv_obf_out)

    # 4. Duplicate/colliding JSON objects and O(N) 8,000-key collision timing.
    dup_spaced = scrub_sensitive_text(
        '{"a": "Authorization: Bearer secret_tok_123",'
        ' "a": "ok", "status": "CARD_EXPIRED"}'
    )
    self.assertNotIn("secret_tok_123", dup_spaced)
    parsed_dup_spaced = json.loads(dup_spaced)
    self.assertEqual(parsed_dup_spaced["status"], "CARD_EXPIRED")
    self.assertIn("a", parsed_dup_spaced)
    self.assertIn("a#2", parsed_dup_spaced)
    self.assertIn("ok", parsed_dup_spaced.values())

    dup_compact = scrub_sensitive_text(
        '{"a":"Authorization: Bearer secret_tok_123",'
        '"b":"keep_me","a":"ok","tail":"CARD_EXPIRED"}'
    )
    self.assertNotIn("secret_tok_123", dup_compact)
    parsed_dup_compact = json.loads(dup_compact)
    self.assertEqual(parsed_dup_compact["b"], "keep_me")
    self.assertEqual(parsed_dup_compact["tail"], "CARD_EXPIRED")
    self.assertIn("a", parsed_dup_compact)
    self.assertIn("a#2", parsed_dup_compact)
    self.assertIn("ok", parsed_dup_compact.values())

    url_coll_1 = scrub_sensitive_text(
        '{"https://u:sec1@x.com": "CARD_EXPIRED",'
        ' "https://u:sec2@x.com": "ok"}'
    )
    self.assertNotIn("sec1", url_coll_1)
    self.assertNotIn("sec2", url_coll_1)
    parsed_url_1 = json.loads(url_coll_1)
    self.assertEqual(len(parsed_url_1), 2)
    self.assertEqual(set(parsed_url_1.values()), {"CARD_EXPIRED", "ok"})

    url_coll_2 = scrub_sensitive_text(
        '{"https://u:s1@x.com": "Authorization: Bearer secret_tok_123",'
        ' "https://u:s2@x.com": "ok", "status": "CARD_EXPIRED"}'
    )
    for leak in ("s1@x.com", "s2@x.com", "secret_tok_123"):
      self.assertNotIn(leak, url_coll_2)
    parsed_url_2 = json.loads(url_coll_2)
    self.assertEqual(len(parsed_url_2), 3)
    self.assertEqual(parsed_url_2["status"], "CARD_EXPIRED")
    self.assertIn("ok", parsed_url_2.values())

    benign_dup = scrub_sensitive_text('{"a": "ok1", "a": "ok2"}')
    self.assertIsInstance(json.loads(benign_dup), dict)
    self.assertIn("ok1", benign_dup)
    self.assertIn("ok2", benign_dup)

    prefix_32 = (
        " ".join(json.dumps({f"k{i}": f"v{i}"}) for i in range(32)) + " "
    )
    post_compact_raw = (
        prefix_32 + '{"a":"Authorization: Bearer secret_tok_123",'
        '"b":"keep_me","tail":"CARD_EXPIRED"}'
    )
    post_compact_out = scrub_sensitive_text(post_compact_raw)
    self.assertTrue(post_compact_out.startswith(prefix_32))
    self.assertNotIn("secret_tok_123", post_compact_out)
    parsed_post_compact = json.loads(post_compact_out[len(prefix_32) :])
    self.assertEqual(parsed_post_compact["b"], "keep_me")
    self.assertEqual(parsed_post_compact["tail"], "CARD_EXPIRED")

    # Both sizes exceed the 2048-entry LRU cache so scaling is cache-neutral.
    data_4k = {f"https://u:sec{i}@x.com": i for i in range(4000)}
    data_8k = {f"https://u:sec{i}@x.com": i for i in range(8000)}
    scrubbed_8k_box: list[dict[str, object]] = []

    def _run_4k(_: str) -> str:
      scrub_sensitive_data(data_4k)
      return ""

    def _run_8k(_: str) -> str:
      scrubbed_8k_box.clear()
      scrubbed_8k_box.append(scrub_sensitive_data(data_8k))
      return ""

    _, elapsed_4k = _timed_scrub_median_sec(_run_4k, "")
    _, elapsed_8k = _timed_scrub_median_sec(_run_8k, "")
    self.assertEqual(len(scrubbed_8k_box[0]), 8000)
    self.assertTrue(all("sec" not in k for k in scrubbed_8k_box[0]))
    self.assertLess(elapsed_8k, 3.0)
    self.assertLess(elapsed_8k / max(elapsed_4k, 0.01), 3.5)

    # 5. Consistent null/true/false count-key policy across all entrypoints.
    count_keys = (
        "token_count",
        "cookies",
        "cookie_count",
        "credential_count",
        "credentials_count",
        "auth_count",
        "auth_retry_count",
        "auth_failure_count",
        "auth.v1.token_count",
    )
    prefix_260 = [json.dumps({f"k{i}": i}) for i in range(260)]
    for k in count_keys:
      for lit, py_val in (("null", None), ("true", True), ("false", False)):
        with self.subTest(count_key=k, literal=lit):
          self.assertEqual(scrub_sensitive_data({k: py_val}), {k: py_val})
          self.assertEqual(
              json.loads(scrub_sensitive_text(json.dumps({k: py_val}))),
              {k: py_val},
          )
          nested_tail = json.dumps(
              {
                  "wrap": json.dumps(
                      {
                          "batch": prefix_260,
                          "tail": json.dumps({k: py_val}),
                      }
                  )
              }
          )
          nested_out = scrub_sensitive_text(nested_tail)
          tail_inner = json.loads(json.loads(nested_out)["wrap"])["tail"]
          self.assertIn(f'"{k}": {lit}', tail_inner)
          self.assertEqual(scrub_sensitive_text(f"{k}: {lit}"), f"{k}: {lit}")
          self.assertEqual(scrub_sensitive_text(f"{k}={lit}"), f"{k}={lit}")

          self.assertEqual(scrub_sensitive_data({k: lit}), {k: "[REDACTED]"})
          self.assertEqual(
              json.loads(scrub_sensitive_text(json.dumps({k: lit}))),
              {k: "[REDACTED]"},
          )

    self.assertEqual(
        scrub_sensitive_text("auth:v1:token_count: null"),
        "auth:v1:token_count: null",
    )
    self.assertEqual(
        scrub_sensitive_text("auth:v1:token_count: true"),
        "auth:v1:token_count: true",
    )
    self.assertEqual(
        scrub_sensitive_text("auth:v1:token_count=false"),
        "auth:v1:token_count=false",
    )
    scrubbed_colon_quoted = scrub_sensitive_text('auth:v1:token_count: "true"')
    self.assertIn("auth:v1:token_count:", scrubbed_colon_quoted)
    self.assertIn("[REDACTED]", scrubbed_colon_quoted)
    self.assertNotIn("true", scrubbed_colon_quoted)

    self.assertEqual(
        scrub_sensitive_text("password.token_count: true"),
        "password.token_count: [REDACTED]",
    )
    self.assertEqual(
        json.loads(scrub_sensitive_text('{"password.token_count": false}')),
        {"password.token_count": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"password.token_count": "false"}),
        {"password.token_count": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"password.token_count": 1500}),
        {"password.token_count": "[REDACTED]"},
    )
    self.assertEqual(
        scrub_sensitive_data({"password.token_count": False}),
        {"password.token_count": "[REDACTED]"},
    )
    self.assertEqual(
        json.loads(
            scrub_sensitive_text(
                '{"password": null, "api_key": true, "secret": false}'
            )
        ),
        {
            "password": "[REDACTED]",
            "api_key": "[REDACTED]",
            "secret": "[REDACTED]",
        },
    )

    # 6. Escaped fallback secrets/PEM, O(N) PEM, Set-Cookie/container diags,
    # ANSI/HTML escapes, short status tokens.
    oversized_prefix = "INFO: ok\n" * 60000
    secret_variants = [
        (
            "bearer_space",
            "Bearer SuperSecretToken123456",
            "SuperSecretToken123456",
        ),
        (
            "basic_tab",
            "\tBasic dXNlcjpTdXBlclNlY3JldA==",
            "dXNlcjpTdXBlclNlY3JldA==",
        ),
        (
            "oauth_ya29",
            "ya29" + ".a0ARrdaM9SuperSecretYa29TokenValue12345",
            "SuperSecretYa29TokenValue12345",
        ),
        (
            "google_api_key",
            "AIza" + "SyDummyKeyForTest1234567890abcdefghi",
            "SyDummyKeyForTest1234567890abcdefghi",
        ),
        (
            "openai_proj_key",
            "sk-proj-" + "SuperSecretKey1234567890",
            "SuperSecretKey1234567890",
        ),
        (
            "github_classic_cr",
            "\r" + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz12",
            "1234567890abcdefghijklmnopqrstuvwxyz12",
        ),
        (
            "github_fine_grained",
            "github_pat_"
            + "11ABCDEFG0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdef",
            "11ABCDEFG0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdef",
        ),
        (
            "bearer_tab",
            "Bearer\tSuperSecretToken123456",
            "SuperSecretToken123456",
        ),
    ]
    for label, secret, canary in secret_variants:
      with self.subTest(oversized_escaped_secret=label):
        payload = json.dumps(
            {"log": oversized_prefix + secret + "\nERROR: CARD_EXPIRED"}
        )
        scrubbed = scrub_sensitive_text(payload)
        self.assertNotIn(canary, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)
        self.assertIn("ERROR: CARD_EXPIRED", scrubbed)

    flat_escaped_items = ",".join(['"\\u0041"'] * 2060)
    post_limit_inner = json.dumps(
        {
            "auth": "Bearer SuperSecretToken123456",
            "key": "sk-proj-" + "SuperSecretKey1234567890",
            "stdout_lines": [
                "-----BEGIN RSA PRIVATE KEY-----",
                "MIIEpAIBAAKCAQEA0123456789abcdef0123456789abcdef",
                "ERROR: CARD_EXPIRED",
            ],
        }
    )
    post_limit_payload = (
        '{"items": ['
        + flat_escaped_items
        + '], "tail": '
        + json.dumps(post_limit_inner)
        + "}"
    )
    post_limit_scrubbed = scrub_sensitive_text(post_limit_payload)
    self.assertNotIn("SuperSecretToken123456", post_limit_scrubbed)
    self.assertNotIn("SuperSecretKey1234567890", post_limit_scrubbed)
    self.assertNotIn("MIIEpAIB", post_limit_scrubbed)
    self.assertIn("ERROR: CARD_EXPIRED", post_limit_scrubbed)

    pem_wrapper_530k = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "pad": "x" * 530000,
                    "stdout_lines": [
                        "-----BEGIN RSA PRIVATE KEY-----",
                        "Proc-Type: 4,ENCRYPTED",
                        "MIIEpAIBAAKCAQEA0123456789abcdef0123456789abcdef",
                        "ERROR: CARD_EXPIRED",
                    ],
                }
            )
        }
    )
    pem_530k_scrubbed = scrub_sensitive_text(pem_wrapper_530k)
    self.assertNotIn("MIIEpAIB", pem_530k_scrubbed)
    self.assertNotIn("Proc-Type", pem_530k_scrubbed)
    self.assertIn("ERROR: CARD_EXPIRED", pem_530k_scrubbed)

    pem_wrapper_540k = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "pad": "x" * 540000,
                    "stdout_lines": [
                        "-----BEGIN PRIVATE KEY-----",
                        "dGVzdHRlc3R0ZXN0",
                        "CARD_EXPIRED",
                    ],
                }
            )
        }
    )
    pem_540k_scrubbed = scrub_sensitive_text(pem_wrapper_540k)
    self.assertNotIn("dGVzdHRlc3R0ZXN0", pem_540k_scrubbed)
    self.assertIn("CARD_EXPIRED", pem_540k_scrubbed)

    pem_wrapper_550k = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "pad": "x" * 550000,
                    "stdout_lines": [
                        "-----BEGIN PRIVATE KEY-----",
                        "dGVzdHRlc3R0ZXN0",
                        "bW9yZWJhc2U2NA==",
                        "CARD_EXPIRED",
                    ],
                }
            )
        }
    )
    pem_550k_scrubbed = scrub_sensitive_text(pem_wrapper_550k)
    self.assertNotIn("dGVzdHRlc3R0ZXN0", pem_550k_scrubbed)
    self.assertNotIn("bW9yZWJhc2U2NA==", pem_550k_scrubbed)
    self.assertIn("CARD_EXPIRED", pem_550k_scrubbed)

    non_array_pem_log = (
        oversized_prefix
        + "-----BEGIN RSA PRIVATE KEY-----\n"
        + "MIIEpAIBAAKCAQEA0123456789abcdef\n"
        + "ERROR: CARD_EXPIRED"
    )
    non_array_pem_scrubbed = scrub_sensitive_text(non_array_pem_log)
    self.assertNotIn("MIIEpAIB", non_array_pem_scrubbed)
    self.assertIn("[REDACTED]", non_array_pem_scrubbed)
    self.assertIn("ERROR: CARD_EXPIRED", non_array_pem_scrubbed)

    begin_1k = "-----BEGIN " * 1000
    begin_4k = "-----BEGIN " * 4000
    begin_scaling_cases = [
        ("raw", begin_1k, begin_4k, False),
        (
            "dict",
            '{"pad": "' + begin_1k + '", "status": "CARD_EXPIRED"}',
            '{"pad": "' + begin_4k + '", "status": "CARD_EXPIRED"}',
            True,
        ),
        ("array", '["' + begin_1k + '"]', '["' + begin_4k + '"]', False),
        (
            "escaped_array",
            '[\\"' + begin_1k + '\\"]',
            '[\\"' + begin_4k + '\\"]',
            False,
        ),
    ]
    for label, p_1k, p_4k, check_diag in begin_scaling_cases:
      with self.subTest(pem_begin_scaling=label):
        out_1k, dt_1k = _timed_scrub_median_sec(scrub_sensitive_text, p_1k)
        out_4k, dt_4k = _timed_scrub_median_sec(scrub_sensitive_text, p_4k)
        self.assertLess(dt_4k, 2.0)
        self.assertLess(dt_4k / max(dt_1k, 0.005), 6.0)
        if check_diag:
          self.assertIn("CARD_EXPIRED", out_1k)
          self.assertIn("CARD_EXPIRED", out_4k)

    cookie_diag_cases = [
        (
            "Set-Cookie: sid=FirstCanary; CustomExtFlag,"
            " status=CARD_EXPIRED, other=SecondCanary",
            "Set-Cookie: [REDACTED], status=CARD_EXPIRED, [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; CustomExtFlag,"
            " CARD_EXPIRED, other=SecondCanary",
            "Set-Cookie: [REDACTED], CARD_EXPIRED, [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; CustomExtFlag,"
            " CARD_EXPIRED; other=SecondCanary",
            "Set-Cookie: [REDACTED], CARD_EXPIRED; [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; SameParty; CustomExtFlag,"
            " status=CARD_EXPIRED, other=SecondCanary",
            "Set-Cookie: [REDACTED], status=CARD_EXPIRED, [REDACTED]",
        ),
        (
            "Set-Cookie: sid=FirstCanary; CustomExtFlag, status=CARD_EXPIRED",
            "Set-Cookie: [REDACTED], status=CARD_EXPIRED",
        ),
        (
            'Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED"};'
            " other=SecondCanary",
            'Cookie: [REDACTED]; {"error":"CARD_EXPIRED"}; [REDACTED]',
        ),
        (
            "Cookie: sid=FirstCanary; [CARD_EXPIRED]; other=SecondCanary",
            "Cookie: [REDACTED]; [CARD_EXPIRED]; [REDACTED]",
        ),
        (
            "Cookie: sid=FirstCanary; (CARD_EXPIRED); other=SecondCanary",
            "Cookie: [REDACTED]; (CARD_EXPIRED); [REDACTED]",
        ),
        (
            'Cookie: sid=a; {"error":"CARD_EXPIRED"}',
            'Cookie: [REDACTED]; {"error":"CARD_EXPIRED"}',
        ),
    ]
    for raw_cookie, expected_cookie in cookie_diag_cases:
      with self.subTest(cookie_diag=raw_cookie):
        self.assertEqual(scrub_sensitive_text(raw_cookie), expected_cookie)

    cookie_mixed_secret = scrub_sensitive_text(
        'Cookie: sid=FirstCanary; {"password":"S1","error":"CARD_EXPIRED"};'
        " other=SecondCanary"
    )
    self.assertNotIn("FirstCanary", cookie_mixed_secret)
    self.assertNotIn("SecondCanary", cookie_mixed_secret)
    self.assertNotIn("S1", cookie_mixed_secret)
    self.assertIn("CARD_EXPIRED", cookie_mixed_secret)

    ansi_550k = json.dumps(
        {
            "log": ("x" * 550000) + "\x1b[31mWARN\x1b[0m ERROR: CARD_EXPIRED",
            "status": "CARD_EXPIRED",
        }
    )
    ansi_550k_scrubbed = scrub_sensitive_text(ansi_550k)
    self.assertEqual(json.loads(ansi_550k_scrubbed)["log"], "[REDACTED]")
    self.assertEqual(json.loads(ansi_550k_scrubbed)["status"], "CARD_EXPIRED")
    self.assertEqual(ansi_550k_scrubbed.count("CARD_EXPIRED"), 1)

    html_esc_560k = (
        '{"log": "' + ("x" * 560000) + '\\u003cERROR\\u003e: CARD_EXPIRED"}'
    )
    html_esc_560k_scrubbed = scrub_sensitive_text(html_esc_560k)
    self.assertIn("CARD_EXPIRED", html_esc_560k_scrubbed)

    obfuscated_560k = '{"log": "' + ("x" * 560000) + '\\u0070assword=Secret"}'
    obfuscated_560k_scrubbed = scrub_sensitive_text(obfuscated_560k)
    self.assertNotIn("Secret", obfuscated_560k_scrubbed)
    self.assertIn("[REDACTED]", obfuscated_560k_scrubbed)

    short_status_cases = [
        (
            "http503_retry_econnreset",
            [
                "-----BEGIN PRIVATE KEY-----",
                "dGVzdHRlc3R0ZXN0",
                "HTTP503",
                "RETRY",
                "ECONNRESET",
            ],
            ["[REDACTED]", "HTTP503", "RETRY", "ECONNRESET"],
        ),
        (
            "http401_abort",
            [
                "-----BEGIN PRIVATE KEY-----",
                "dGVzdHRlc3R0ZXN0",
                "HTTP401",
                "ABORT",
            ],
            ["[REDACTED]", "HTTP401", "ABORT"],
        ),
    ]
    for label, raw_lines, expected_lines in short_status_cases:
      with self.subTest(short_status_tokens=label):
        self.assertEqual(scrub_sensitive_data(raw_lines), expected_lines)
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(raw_lines))),
            expected_lines,
        )

    # Double-encoded >512 KiB payloads across all secret classes.
    double_encoded_secrets = [
        ("bearer", "Bearer S3CR3T_B1_CANARY", "S3CR3T_B1_CANARY"),
        (
            "basic",
            "Basic dXNlcjpTM0NSM1RfQkFTSUM=",
            "dXNlcjpTM0NSM1RfQkFTSUM=",
        ),
        (
            "oauth_tok",
            "ya" + "29.S3CR3T_YA_0123456789abcdef",
            "S3CR3T_YA",
        ),
        (
            "api_key",
            "AI" + "zaSyDummyS3CR3T_AIZA_01234567890abcde",
            "S3CR3T_AIZA",
        ),
        (
            "sk_tok",
            "sk" + "-proj-S3CR3T_SK_0123456789abcdefghij",
            "S3CR3T_SK",
        ),
        (
            "gh_tok",
            "gh" + "p_S3CR3TGH0123456789abcdefghijklmnopqr",
            "S3CR3TGH",
        ),
        (
            "gh_pat",
            "github"
            + "_pat_11S3CR3TPAT01234567890_"
            + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456",
            "S3CR3TPAT",
        ),
    ]
    pad_530k = "x" * 530000
    info_60k = "INFO: ok\n" * 60000
    for sec_label, sec_val, canary in double_encoded_secrets:
      with self.subTest(esc_json_wrapped_dict=sec_label):
        payload = json.dumps(
            {
                "wrapper": json.dumps(
                    {
                        "pad": pad_530k,
                        "msg": f"x\n{sec_val}\nCARD_EXPIRED",
                    }
                )
            }
        )
        out = scrub_sensitive_text(payload)
        self.assertNotIn(canary, out)

      with self.subTest(esc_json_wrapped_str=sec_label):
        inner_str = info_60k + f"\t{sec_val}\r\nERROR: CARD_EXPIRED"
        payload = json.dumps({"wrap": json.dumps(inner_str)})
        out = scrub_sensitive_text(payload)
        self.assertNotIn(canary, out)

      with self.subTest(esc_json_top_double_str=sec_label):
        inner_str = info_60k + f"\t{sec_val}\r\nERROR: CARD_EXPIRED"
        payload = json.dumps(json.dumps(inner_str))
        out = scrub_sensitive_text(payload)
        self.assertNotIn(canary, out)

    wrapped_auth_tab = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "pad": pad_530k,
                    "msg": "Authorization:\tBearer\tS3CR3T_AT\nCARD_EXPIRED",
                }
            )
        }
    )
    self.assertNotIn("S3CR3T_AT", scrub_sensitive_text(wrapped_auth_tab))

    wrapped_kv = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "pad": pad_530k,
                    "msg": "token=S3CR3T_KV\npassword=S3CR3T_PW\nCARD_EXPIRED",
                }
            )
        }
    )
    wrapped_kv_out = scrub_sensitive_text(wrapped_kv)
    self.assertNotIn("S3CR3T_KV", wrapped_kv_out)
    self.assertNotIn("S3CR3T_PW", wrapped_kv_out)

    sk_post_2k = "sk" + "-proj-S3CR3T_2K_SK_0123456789abcdefghij"
    post_2k_payload = json.dumps(
        {
            "wrapper": json.dumps(
                {
                    "items": [json.dumps({"i": i}) for i in range(2100)],
                    "tail": json.dumps(
                        "hdr\nBearer S3CR3T_2K\n"
                        + sk_post_2k
                        + "\nERROR: CARD_EXPIRED"
                    ),
                }
            )
        }
    )
    post_2k_out = scrub_sensitive_text(post_2k_payload)
    self.assertNotIn("S3CR3T_2K", post_2k_out)
    self.assertNotIn(sk_post_2k, post_2k_out)
    self.assertNotIn("S3CR3T_2K_SK", post_2k_out)

    for esc_label, esc_msg, esc_canary in [
        ("formfeed_bearer", "hdr\fBearer S3CR3T_F\nCARD_EXPIRED", "S3CR3T_F"),
        ("backspace_token", "hdr\btoken=S3CR3T_B\nCARD_EXPIRED", "S3CR3T_B"),
    ]:
      with self.subTest(esc_json_ctrl_fail_closed=esc_label):
        ctrl_payload = json.dumps({"pad": pad_530k, "msg": esc_msg})
        self.assertNotIn(esc_canary, scrub_sensitive_text(ctrl_payload))

    bs3_payload = (
        '{"pad": "'
        + pad_530k
        + r'", "msg": "foo\\\nBearer S3CR3T_BS3\nERROR: CARD_EXPIRED"}'
    )
    bs3_out = scrub_sensitive_text(bs3_payload)
    self.assertNotIn("S3CR3T_BS3", bs3_out)
    self.assertIn("ERROR: CARD_EXPIRED", bs3_out)

    # Large JSON strings with unicode whitespace, ANSI CSI, and HTML escapes.
    pad_555k = "x" * 555000
    u_ws_cases = [
        ("u0a_bearer", r"\u000aBearer S3CR3T_U0A", "S3CR3T_U0A"),
        ("u09_bearer", r" Bearer\u0009S3CR3T_U09", "S3CR3T_U09"),
        (
            "u0a_oauth",
            r"\u000a" + "ya" + "29.S3CR3T_UYA_0123456789abcdef",
            "S3CR3T_UYA",
        ),
        (
            "u0a_sk",
            r"\u000a" + "sk" + "-proj-S3CR3T_USK_0123456789abcdefghij",
            "S3CR3T_USK",
        ),
        ("u0d_token", r"\u000dtoken=S3CR3T_U0D", "S3CR3T_U0D"),
        ("u0a_jwt", r"\u000ajwt=S3CR3T_UJWT", "S3CR3T_UJWT"),
        ("u0a_auth", r"\u000aauth=S3CR3T_UAUTH", "S3CR3T_UAUTH"),
        (
            "u0a_auth_hdr",
            r"\u000aAuthorization: Bearer S3CR3T_UAUTH_B",
            "S3CR3T_UAUTH_B",
        ),
        (
            "u0a_pem",
            r"\u000a-----BEGIN PRIVATE KEY-----\u000aMIIEvgIBADANBgkq",
            "MIIEvgIBADANBgkq",
        ),
    ]
    for u_label, u_snippet, u_canary in u_ws_cases:
      with self.subTest(esc_unicode_ws=u_label):
        u_payload = '{"log": "' + pad_555k + u_snippet + '"}'
        u_out = scrub_sensitive_text(u_payload)
        self.assertNotIn(u_canary, u_out)
        self.assertNotIn("[REDACTED]]", u_out)

    for b_label, b_snippet, b_canary in [
        ("bare_esc_bearer", r"\u001bBearer S3CR3T_1B", "S3CR3T_1B"),
        ("bare_esc_token", r"\u001btoken=S3CR3T_1BT", "S3CR3T_1BT"),
    ]:
      with self.subTest(esc_bare_ctrl=b_label):
        b_payload = '{"log": "' + pad_555k + b_snippet + '"}'
        self.assertNotIn(b_canary, scrub_sensitive_text(b_payload))

    csi_cases = [
        (
            "csi_bearer",
            r"\u001b[31mBearer S3CR3T_CSI\u001b[0m ERROR: CARD_EXPIRED",
            "S3CR3T_CSI",
        ),
        (
            "csi_token",
            r"\u001b[31mtoken=S3CR3T_CSIT\u001b[0m ERROR: CARD_EXPIRED",
            "S3CR3T_CSIT",
        ),
        (
            "csi_auth_hdr",
            r"\u001b[31mAuthorization: Bearer S3CR3T_CSIA\u001b[0m"
            " ERROR: CARD_EXPIRED",
            "S3CR3T_CSIA",
        ),
    ]
    for c_label, c_snippet, c_canary in csi_cases:
      with self.subTest(esc_ansi_csi=c_label):
        c_payload = '{"log": "' + pad_555k + c_snippet + '"}'
        c_out = scrub_sensitive_text(c_payload)
        self.assertNotIn(c_canary, c_out)
        self.assertNotIn("[REDACTED]]", c_out)
        self.assertEqual(json.loads(c_out)["log"], "[REDACTED]")

    csi_extra_cases = [
        (
            "csi_split_key",
            r" tok\u001b[31men=S3CR3T_SPLITK ERROR: CARD_EXPIRED",
            "S3CR3T_SPLITK",
        ),
        (
            "csi_oauth",
            r"\u001b[31m"
            + "ya"
            + "29.S3CR3T_CSIOAUTH_0123456789"
            + r"\u001b[0m ERROR: CARD_EXPIRED",
            "S3CR3T_CSIOAUTH",
        ),
    ]
    for c_label, c_snippet, c_canary in csi_extra_cases:
      with self.subTest(esc_ansi_csi_extra=c_label):
        c_payload = '{"log": "' + pad_555k + c_snippet + '"}'
        c_out = scrub_sensitive_text(c_payload)
        self.assertNotIn(c_canary, c_out)
        self.assertNotIn("[REDACTED]]", c_out)
        self.assertEqual(json.loads(c_out)["log"], "[REDACTED]")

    html_sec_cases = [
        (
            "u26_token",
            r"\u0026token=S3CR3T_26\nERROR: CARD_EXPIRED",
            "S3CR3T_26",
        ),
        (
            "u3c_bearer",
            r"\u003cBearer S3CR3T_3C\nERROR: CARD_EXPIRED",
            "S3CR3T_3C",
        ),
        (
            "u3e_oauth",
            r"\u003e"
            + "ya"
            + "29.S3CR3T_3E_0123456789abcdef"
            + r"\nERROR: CARD_EXPIRED",
            "S3CR3T_3E",
        ),
        (
            "u26_auth_hdr",
            r"\u0026Authorization: Bearer S3CR3T_26A\nERROR: CARD_EXPIRED",
            "S3CR3T_26A",
        ),
    ]
    for h_label, h_snippet, h_canary in html_sec_cases:
      with self.subTest(esc_html_delims=h_label):
        h_payload = '{"log": "' + pad_555k + h_snippet + '"}'
        h_out = scrub_sensitive_text(h_payload)
        self.assertNotIn(h_canary, h_out)
        self.assertNotIn("[REDACTED]]", h_out)
        self.assertIn("ERROR: CARD_EXPIRED", h_out)

    benign_u26_560k = (
        '{"log": "' + ("x" * 560000) + r'A\u0026B ERROR: CARD_EXPIRED"}'
    )
    self.assertIn("ERROR: CARD_EXPIRED", scrub_sensitive_text(benign_u26_560k))

    # Escaped JSON and leading Cookie diagnostic containers.
    esc_cookie_cases = [
        (
            "c_esc_550k_log_cookie_json",
            ' Cookie: sid=FirstCanary; {"password":"S1",'
            '"error":"CARD_EXPIRED"}; other=SecondCanary',
            ["FirstCanary", "S1", "SecondCanary"],
        ),
        (
            "c_esc_550k_log_cookie_bearer",
            ' Cookie: sid=FirstCanary; {"auth":"Bearer S3CR3T_CB",'
            '"error":"CARD_EXPIRED"}; other=SecondCanary',
            ["FirstCanary", "S3CR3T_CB", "SecondCanary"],
        ),
        (
            "near_end_clean",
            ' Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED"};'
            " other=SecondCanary",
            ["FirstCanary", "SecondCanary"],
        ),
        (
            "far_from_end_clean",
            ' Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED"};'
            " other=SecondCanary " + ("z" * 2000),
            ["FirstCanary", "SecondCanary"],
        ),
    ]
    for ck_label, ck_tail, ck_canaries in esc_cookie_cases:
      with self.subTest(esc_cookie_container=ck_label):
        ck_payload = json.dumps({"log": pad_555k + ck_tail})
        ck_out = scrub_sensitive_text(ck_payload)
        for ck_canary in ck_canaries:
          self.assertNotIn(ck_canary, ck_out)
        self.assertIn("CARD_EXPIRED", ck_out)
        ck_parsed = json.loads(ck_out)
        self.assertIn("CARD_EXPIRED", ck_parsed["log"])

    unclosed_esc_container = json.dumps(
        {
            "log": (
                pad_555k
                + ' Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED";'
                + " other=SecondCanary"
            )
        }
    )
    unclosed_out = scrub_sensitive_text(unclosed_esc_container)
    self.assertNotIn("FirstCanary", unclosed_out)
    self.assertNotIn("SecondCanary", unclosed_out)
    self.assertIn("log", json.loads(unclosed_out))

    non_diag_cookie_container = json.dumps(
        {
            "log": (
                pad_555k
                + ' Cookie: sid=FirstCanary; {"meta":"SecretM"};'
                + " other=SecondCanary"
            )
        }
    )
    with self.subTest(esc_cookie_container="non_diag_cookie_container"):
      non_diag_out = scrub_sensitive_text(non_diag_cookie_container)
      for nd_canary in ["FirstCanary", "SecretM", "SecondCanary"]:
        self.assertNotIn(nd_canary, non_diag_out)
      self.assertIn("log", json.loads(non_diag_out))

    self.assertEqual(
        scrub_sensitive_text(
            'Cookie: {"error":"CARD_EXPIRED"}; other=SecondCanary'
        ),
        'Cookie: {"error":"CARD_EXPIRED"}; [REDACTED]',
    )
    leading_mixed = scrub_sensitive_text(
        'Cookie: {"password":"S1","error":"CARD_EXPIRED"}; other=SecondCanary'
    )
    self.assertNotIn("S1", leading_mixed)
    self.assertNotIn("SecondCanary", leading_mixed)
    self.assertIn("CARD_EXPIRED", leading_mixed)
    self.assertEqual(
        scrub_sensitive_text('Cookie: {"error":"CARD_EXPIRED"}'),
        "Cookie: [REDACTED]",
    )

    # Large-JSON ANSI escapes fail closed while keeping sibling fields.
    ansi_fail_closed_cases = [
        (
            "ansi_split_mixed",
            "\x1b[31mtoken=S3CR3T_TK Bear\x1b[0mer S3CR3T_2",
            ["S3CR3T_TK", "S3CR3T_2"],
        ),
        (
            "ansi_split_password",
            " pass\x1b[31mword=S3CR3T_PW",
            ["S3CR3T_PW"],
        ),
        (
            "ansi_split_sk",
            " " + "sk" + "-\x1b[0mS3CR3T_SK_0123456789abcdef",
            ["S3CR3T_SK_0123456789abcdef"],
        ),
        (
            "ansi_split_oauth",
            " " + "ya" + "29.\x1b[0mS3CR3T_YA_0123456789abcdef",
            ["S3CR3T_YA_0123456789abcdef"],
        ),
        (
            "ansi_unspaced_bearer",
            "pad\x1b[31mBear\x1b[0mer S3CR3T_B2",
            ["S3CR3T_B2"],
        ),
        (
            "ansi_mid_bearer",
            " Bearer prefix\x1b[0mS3CR3T_SUFFIX",
            ["S3CR3T_SUFFIX"],
        ),
        (
            "ansi_mid_auth_bearer",
            " Authorization: Bearer prefix\x1b[0mS3CR3T_SUFFIX",
            ["S3CR3T_SUFFIX"],
        ),
        (
            "ansi_mid_oauth",
            " " + "ya" + "29.prefix\x1b[0mS3CR3T_SUFFIX",
            ["S3CR3T_SUFFIX"],
        ),
        (
            "ansi_pem_header",
            "\x1b[31m-----BEGIN PRIVATE KEY-----\x1b[0m\n"
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC7",
            ["MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKg"],
        ),
        (
            "ansi_pem_body",
            "\x1b[31m"
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC7"
            "\x1b[0m",
            ["MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKg"],
        ),
    ]
    for a_label, a_snippet, a_canaries in ansi_fail_closed_cases:
      with self.subTest(ansi_fail_closed=a_label):
        a_payload = json.dumps(
            {"log": pad_555k + a_snippet, "status": "CARD_EXPIRED"}
        )
        a_out = scrub_sensitive_text(a_payload)
        for a_canary in a_canaries:
          self.assertNotIn(a_canary, a_out)
        a_parsed = json.loads(a_out)
        self.assertEqual(a_parsed["log"], "[REDACTED]")
        self.assertEqual(a_parsed["status"], "CARD_EXPIRED")

    # JSON-escaped forward slashes in >512 KiB fallback.
    slash_escape_cases = [
        (
            "FALLBACK_ESC_SLASH_BASIC",
            r" Basic dXNl\/cjpzZWNyZXRwYXNzMTIz ERROR: CARD_EXPIRED",
            ["dXNl", "cjpzZWNyZXRwYXNzMTIz"],
        ),
        (
            "FALLBACK_ESC_SLASH_AUTH_BEARER",
            r" Authorization: Bearer tok1\/secret_tail ERROR: CARD_EXPIRED",
            ["tok1", "secret_tail"],
        ),
        (
            "FALLBACK_ESC_SLASH_TRUNC_PEM",
            r"\n-----BEGIN PRIVATE KEY-----\nMIIE\/gIBADANBgkq"
            r"hkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC3\nERROR: CARD_EXPIRED",
            ["MIIE", "gIBADANBgkq", "wggSkAgEAAoIBAQC3"],
        ),
        (
            "FALLBACK_ESC_SLASH_URL_CRED",
            r" https:\/\/admin:SuperSecret123@example.com\/api"
            " ERROR: CARD_EXPIRED",
            ["SuperSecret123"],
        ),
    ]
    for s_label, s_snippet, s_canaries in slash_escape_cases:
      with self.subTest(slash_escape=s_label):
        s_payload = '{"log": "' + pad_555k + s_snippet + '"}'
        s_out = scrub_sensitive_text(s_payload)
        for s_canary in s_canaries:
          self.assertNotIn(s_canary, s_out)
        s_parsed = json.loads(s_out)
        self.assertIn("CARD_EXPIRED", s_parsed["log"])

    with self.subTest(slash_escape="FALLBACK_ESC_DOUBLE_SLASH_BASIC"):
      ds_payload = (
          '{"log": "'
          + pad_555k
          + r" Basic dXNl\\/cjpzZWNyZXRwYXNzMTIz ERROR: CARD_EXPIRED"
          + '"}'
      )
      ds_out = scrub_sensitive_text(ds_payload)
      self.assertNotIn("dXNl", ds_out)
      self.assertNotIn("cjpzZWNyZXRwYXNzMTIz", ds_out)
      self.assertEqual(json.loads(ds_out)["log"], "[REDACTED]")

    # Cookie diagnostic JSON keys, paren container, quote parity, Bearer suffix.
    cookie_diag_scope_cases = [
        (
            "leading_non_allowlisted",
            'Cookie: {"c_user": "SecretCookieVal", "err": "CARD_EXPIRED"};'
            " sid=SecondSecret",
            ["SecretCookieVal", "SecondSecret"],
        ),
        (
            "mid_header_non_allowlisted",
            'Cookie: sid=FirstSecret; {"c_user": "SecretCookieVal",'
            ' "err": "CARD_EXPIRED"}; sid2=SecondSecret',
            ["FirstSecret", "SecretCookieVal", "SecondSecret"],
        ),
    ]
    for ck_label, ck_text, ck_canaries in cookie_diag_scope_cases:
      with self.subTest(cookie_diag_scope=ck_label):
        ck_out = scrub_sensitive_text(ck_text)
        for ck_canary in ck_canaries:
          self.assertNotIn(ck_canary, ck_out)
        self.assertIn("CARD_EXPIRED", ck_out)

    with self.subTest(cookie_diag_scope="leading_paren_eq"):
      self.assertEqual(
          scrub_sensitive_text(
              "Cookie: (foo=SecretCookieVal; CARD_EXPIRED); sid=SecondSecret"
          ),
          "Cookie: [REDACTED]; [REDACTED]",
      )

    with self.subTest(cookie_diag_scope="esc_single_quote_parity"):
      sq_payload = json.dumps(
          {
              "log": (
                  ("INFO: ok\n" * 65000)
                  + 'Cookie: sid=FirstSecret; {"k": "v", '
                  + "'err': 'CARD_EXPIRED\\'}'}; sid2=SecondSecret"
              )
          }
      )
      sq_out = scrub_sensitive_text(sq_payload)
      self.assertNotIn("FirstSecret", sq_out)
      self.assertNotIn("SecondSecret", sq_out)
      self.assertIn("log", json.loads(sq_out))

    with self.subTest(cookie_diag_scope="esc_unclosed_single_quote"):
      usq_payload = json.dumps(
          {
              "log": (
                  ("INFO: ok\n" * 65000)
                  + 'Cookie: sid=FirstSecret; {"k": "v", '
                  + "'err': 'CARD_EXPIRED}; sid2=SecondSecret"
              )
          }
      )
      usq_out = scrub_sensitive_text(usq_payload)
      self.assertNotIn("FirstSecret", usq_out)
      self.assertNotIn("SecondSecret", usq_out)
      self.assertIn("log", json.loads(usq_out))

    with self.subTest(bearer_redacted_suffix="redacted_suffix_extra"):
      self.assertEqual(
          scrub_sensitive_text(
              "Authorization: Bearer [REDACTED]extra ERROR: CARD_EXPIRED"
          ),
          "Authorization: [REDACTED] [REDACTED] ERROR: CARD_EXPIRED",
      )

    with self.subTest(bearer_redacted_suffix="redacted_idempotent"):
      b_idem = scrub_sensitive_text(
          "Authorization: Bearer [REDACTED] ERROR: CARD_EXPIRED"
      )
      self.assertNotIn("]]", b_idem)
      self.assertEqual(scrub_sensitive_text(b_idem), b_idem)

    pad_info = "INFO: ok\n" * 65_000
    sk_tok = "sk" + "-proj-1234567890abcdefghij"
    ya_tok = "ya" + "29.a0AfH6SMBxSecret"

    # Non-ASCII escapes and Unicode whitespace/controls in >512 KiB JSON.
    non_ascii_585k_cases = [
        (
            "A1_SMART_QUOTES_585K_ENSURE_ASCII",
            json.dumps(
                {
                    "log": (
                        pad_info
                        + "Quote: \u201c"
                        + sk_tok
                        + "\u201d\nError \u2014"
                        + ya_tok
                        + "\n\u2014Cookie: sid=FirstSecret"
                    )
                }
            ),
            [sk_tok, ya_tok, "FirstSecret"],
        ),
    ]
    for na_label, na_payload, na_canaries in non_ascii_585k_cases:
      with self.subTest(non_ascii_585k=na_label):
        na_out = scrub_sensitive_text(na_payload)
        for na_canary in na_canaries:
          self.assertNotIn(na_canary, na_out)
        self.assertEqual(json.loads(na_out)["log"], "[REDACTED]")

    unicode_ws_585k_cases = [
        (
            "A2_NBSP_585K_ENSURE_ASCII",
            json.dumps(
                {
                    "log": (
                        pad_info
                        + "Authorization:\u00a0Bearer\u00a0MySecretToken\n"
                        + "password\u00a0=\u00a0MySecret\n"
                        + "Cookie: sid=FirstSecret"
                    )
                }
            ),
            ["MySecretToken", "MySecret", "FirstSecret"],
        ),
        (
            "A2_NBSP_585K_ENSURE_ASCII_FALSE",
            json.dumps(
                {
                    "log": (
                        pad_info
                        + "Authorization:\u00a0Bearer\u00a0MySecretToken\n"
                        + "password\u00a0=\u00a0MySecret\n"
                        + "Cookie: sid=FirstSecret"
                    )
                },
                ensure_ascii=False,
            ),
            ["MySecretToken", "MySecret", "FirstSecret"],
        ),
        (
            "A2_LS_2028_585K_ENSURE_ASCII",
            json.dumps(
                {
                    "log": (
                        pad_info
                        + "password\u2028=\u2028MySecretA\n"
                        + "password\u2029=\u2029MySecretB\n"
                        + "Cookie: sid=FirstSecret"
                    )
                }
            ),
            ["MySecretA", "MySecretB", "FirstSecret"],
        ),
    ]
    for ws_label, ws_payload, ws_canaries in unicode_ws_585k_cases:
      with self.subTest(unicode_ws_585k=ws_label):
        ws_out = scrub_sensitive_text(ws_payload)
        parsed_ws = json.loads(ws_out)
        for ws_canary in ws_canaries:
          self.assertNotIn(ws_canary, ws_out)
        self.assertIn("INFO: ok", parsed_ws["log"])
        self.assertNotEqual(parsed_ws["log"], "[REDACTED]")

    non_ascii_preserve_cases = [
        (
            "HTML_SAFE_ESCAPES_585K",
            '{"log": "'
            + ("INFO: ok\\n" * 65_000)
            + r"flag\u0026status\u003cCARD_EXPIRED\u003e"
            + ' token=SecretVal"}',
        ),
        (
            "UTF8_ENSURE_ASCII_FALSE_585K",
            json.dumps(
                {
                    "log": (
                        pad_info
                        + "\u9519\u8bef ERROR: CARD_EXPIRED token=SecretVal"
                    )
                },
                ensure_ascii=False,
            ),
        ),
    ]
    for np_label, np_payload in non_ascii_preserve_cases:
      with self.subTest(non_ascii_preserve_585k=np_label):
        np_out = scrub_sensitive_text(np_payload)
        self.assertNotIn("SecretVal", np_out)
        self.assertIn("CARD_EXPIRED", json.loads(np_out)["log"])

    # Escaped-JSON single-quote Cookie container parity in >512 KiB fallback.
    sq_cookie_585k_cases = [
        (
            "560K_COOKIE_ESC_PAREN_SQ_ONLY",
            "Cookie: sid=FirstSecret; ('CARD_EXPIRED\\')', 'x');"
            " sid2=SecondSecret",
            ["FirstSecret", "SecondSecret"],
        ),
        (
            "560K_COOKIE_ESC_BRACK_SQ_ONLY",
            "Cookie: sid=FirstSecret; ['CARD_EXPIRED\\']', 'x'];"
            " sid2=SecondSecret",
            ["FirstSecret", "SecondSecret"],
        ),
        (
            "560K_COOKIE_LEAD_PAREN_SQ_ONLY",
            "Cookie: ('CARD_EXPIRED\\')', 'x'); sid=FirstSecret",
            ["FirstSecret"],
        ),
        (
            "B1_585K_ITS_PAREN",
            "Cookie: sid=FirstSecret; ('it\\'s )x', 'y'); other=SecondSecret",
            ["FirstSecret", "SecondSecret"],
        ),
        (
            "560K_COOKIE_ESC_SQ_THEN_DQ_IN_CONT",
            "Cookie: sid=FirstSecret; ('CARD_EXPIRED\\')', \"x\");"
            " sid2=SecondSecret",
            ["FirstSecret", "SecondSecret"],
        ),
    ]
    for sq_label, sq_snippet, sq_canaries in sq_cookie_585k_cases:
      with self.subTest(cookie_esc_sq_585k=sq_label):
        sq_payload = json.dumps({"log": pad_info + sq_snippet})
        sq_out = scrub_sensitive_text(sq_payload)
        for sq_canary in sq_canaries:
          self.assertNotIn(sq_canary, sq_out)
        self.assertIn("log", json.loads(sq_out))

    with self.subTest(cookie_esc_sq_raw="RAW_ITS_PAREN"):
      raw_sq_out = scrub_sensitive_text(
          r"Cookie: ('it\'s )x', 'y'); other=FirstSecret"
      )
      self.assertNotIn("FirstSecret", raw_sq_out)

    # Strict Cookie diagnostic container allowlist (raw and >512 KiB JSON).
    strict_cookie_cases = [
        (
            "DIAG_TUPLE_LIST_COOKIE",
            'Cookie: [("sessionid", "DemoSessionValue"),'
            ' ("status", "CARD_EXPIRED")]; sid=OuterSid',
            ["DemoSessionValue", "OuterSid"],
            None,
            True,
        ),
        (
            "DIAG_NESTED_LIST_COOKIE",
            'Cookie: [["c_user", "100012345"],'
            ' ["status", "CARD_EXPIRED"]]; sid=OuterSid',
            ["100012345", "OuterSid"],
            None,
            True,
        ),
        (
            "DIAG_DICT_DETAILS_COOKIE_KV",
            'Cookie: {"error": "CARD_EXPIRED",'
            ' "details": "xs=SecretCookieVal; c_user=100012345"};'
            " sid=OuterSid",
            ["SecretCookieVal", "100012345", "OuterSid"],
            "CARD_EXPIRED",
            True,
        ),
        (
            "DIAG_DICT_DETAILS_OPAQUE_LIST",
            'Cookie: {"error": "CARD_EXPIRED",'
            ' "details": ["DemoSessionValue"]}; sid=OuterSid',
            ["DemoSessionValue", "OuterSid"],
            "CARD_EXPIRED",
            False,
        ),
        (
            "DIAG_DICT_NESTED_OPAQUE_DICT_VAL",
            'Cookie: {"error": "CARD_EXPIRED",'
            ' "details": {"xs": "SecretCookieVal",'
            ' "msg": "DemoSessionValue"}}; sid=OuterSid',
            ["SecretCookieVal", "DemoSessionValue", "OuterSid"],
            "CARD_EXPIRED",
            True,
        ),
        (
            "COOKIE_DICT_SMUGGLING",
            'Cookie: {"error": "CARD_EXPIRED; xs=Secret"}; sid=OuterSid',
            ["Secret", "OuterSid"],
            None,
            False,
        ),
        (
            "COOKIE_LABEL_BRACKET_PRESERVE",
            "Cookie: sid=FirstCanary; [ERROR: CARD_EXPIRED];"
            " other=SecondCanary",
            ["FirstCanary", "SecondCanary"],
            "ERROR: CARD_EXPIRED",
            False,
        ),
        (
            "COOKIE_LABEL_PAREN_PRESERVE",
            "Cookie: sid=FirstCanary; (ERROR: CARD_EXPIRED);"
            " other=SecondCanary",
            ["FirstCanary", "SecondCanary"],
            "ERROR: CARD_EXPIRED",
            False,
        ),
    ]
    for (
        sc_label,
        sc_text,
        sc_canaries,
        sc_preserve,
        sc_json,
    ) in strict_cookie_cases:
      with self.subTest(strict_cookie_raw=sc_label):
        sc_raw_out = scrub_sensitive_text(sc_text)
        for sc_canary in sc_canaries:
          self.assertNotIn(sc_canary, sc_raw_out)
        if sc_preserve is not None:
          self.assertIn(sc_preserve, sc_raw_out)
      if sc_json:
        with self.subTest(strict_cookie_585k=sc_label):
          sc_json_out = scrub_sensitive_text(
              json.dumps({"log": pad_info + sc_text})
          )
          for sc_canary in sc_canaries:
            self.assertNotIn(sc_canary, sc_json_out)
          sc_parsed = json.loads(sc_json_out)
          self.assertIn("log", sc_parsed)
          if sc_preserve is not None:
            self.assertIn(sc_preserve, sc_parsed["log"])

    # Escaped-JSON single-quoted, container, and mid-header Cookie
    # continuations above 512 KiB.
    esc_sq_cont_cases = [
        (
            "V_COOKIE_PAIR_ITS_SQ",
            r"Cookie: sid='it\'s_FirstSecret'; other=SecondSecret",
            ["FirstSecret", "SecondSecret"],
            False,
        ),
        (
            "COOKIE_PAIR_BS_IN_SQ_WITH_CONT",
            r"Cookie: sid='prefix\')', 'SecondSecret'; other=ThirdSecret",
            ["SecondSecret", "ThirdSecret"],
            True,
        ),
        (
            "V_COOKIE_PAREN_NO_PAIR",
            r"Cookie: ('CARD_EXPIRED\')', 'SecondSecret')",
            ["SecondSecret"],
            False,
        ),
        (
            "V_SECRET_PAREN_SQ",
            r"secret = ('part1\')', 'SecondSecret')",
            ["SecondSecret"],
            False,
        ),
        (
            "V_SECRET_PAREN_ITS",
            r"api_key = ('it\'s )x', 'MySecretKey')",
            ["MySecretKey"],
            False,
        ),
        (
            "V_PASSWORD_SQ_VALUE_WITH_BS",
            r"password = 'prefix\'; SecondSecret'",
            ["SecondSecret"],
            False,
        ),
        (
            "V_PASSWORD_SQ_ITS_VALUE",
            r"password = 'it\'s_MySecretPassword'",
            ["MySecretPassword"],
            False,
        ),
        (
            "NON_COOKIE_PY_PREFIX_STR_ITS",
            r"secret = b'it\'s_MySecretBytes'",
            ["MySecretBytes"],
            False,
        ),
        (
            "ESC_JSON_SECRET_TUPLE",
            'secret = ("part1", "MySecret")',
            ["MySecret"],
            False,
        ),
        (
            "ESC_JSON_SECRET_CALL",
            'secret = Secret("a", "MySecret")',
            ["MySecret"],
            False,
        ),
        (
            "ESC_JSON_COOKIE_DQ_CONT",
            'Cookie: sid="prefix", "SecondSecret"; other=ThirdSecret',
            ["SecondSecret", "ThirdSecret"],
            False,
        ),
    ]
    for esc_label, esc_text, esc_canaries, check_raw in esc_sq_cont_cases:
      if check_raw:
        with self.subTest(cookie_cont_raw=esc_label):
          esc_raw_out = scrub_sensitive_text(esc_text)
          for esc_canary in esc_canaries:
            self.assertNotIn(esc_canary, esc_raw_out)
      with self.subTest(cookie_cont_585k=esc_label):
        esc_json_out = scrub_sensitive_text(
            json.dumps({"log": pad_info + esc_text})
        )
        for esc_canary in esc_canaries:
          self.assertNotIn(esc_canary, esc_json_out)
        self.assertIn("log", json.loads(esc_json_out))

    with self.subTest(cookie_cont_raw="TRAILING_PROSE_CONTROL"):
      prose_out = scrub_sensitive_text(
          "Cookie: sid=FirstCanary, 'see docs' for info"
      )
      self.assertNotIn("FirstCanary", prose_out)
      self.assertIn("'see docs' for info", prose_out)

    # Cookie diagnostic dict integer bounds and float rejection.
    with self.subTest(strict_cookie_dict="INT_BOUNDS"):
      dict_int_out = scrub_sensitive_text(
          'Cookie: {"error": "CARD_EXPIRED", "code": 401,'
          ' "details": 1234567890123456}; sid=OuterSid'
      )
      self.assertIn("CARD_EXPIRED", dict_int_out)
      self.assertIn("401", dict_int_out)
      self.assertNotIn("1234567890123456", dict_int_out)
      self.assertNotIn("OuterSid", dict_int_out)

    with self.subTest(strict_cookie_dict="FLOAT_REDACTED"):
      dict_float_out = scrub_sensitive_text(
          'Cookie: {"error": "CARD_EXPIRED", "code": 1.5}; sid=OuterSid'
      )
      self.assertIn("CARD_EXPIRED", dict_float_out)
      self.assertNotIn("1.5", dict_float_out)
      self.assertNotIn("OuterSid", dict_float_out)

    # Non-ASCII Unicode format characters fail closed in >512 KiB JSON while
    # normal non-ASCII prose still scrubs secrets and preserves safe tokens.
    for cf_label, cf_text in (
        ("MONGOLIAN_VOWEL_SEP", "password\u180e=\u180eMySecret"),
        ("SOFT_HYPHEN", "password\xad=\xadMySecret"),
    ):
      with self.subTest(unicode_cf_585k=cf_label):
        cf_out = scrub_sensitive_text(
            json.dumps({"log": pad_info + cf_text}, ensure_ascii=False)
        )
        self.assertNotIn("MySecret", cf_out)
        self.assertEqual(json.loads(cf_out)["log"], "[REDACTED]")

    with self.subTest(unicode_cf_585k="SAFE_CJK_PROSE_WITH_SECRET"):
      cjk_out = scrub_sensitive_text(
          json.dumps(
              {
                  "log": (
                      pad_info
                      + "\u65e5\u672c\u8a9e ERROR: CARD_EXPIRED"
                      + " token=SecretVal"
                  )
              },
              ensure_ascii=False,
          )
      )
      self.assertNotIn("SecretVal", cjk_out)
      cjk_parsed = json.loads(cjk_out)
      self.assertIn("CARD_EXPIRED", cjk_parsed["log"])

    # Trailing quoted Cookie continuations without ';' or ', <cookie-item>'
    # scrub all secrets in both raw text and >512 KiB JSON while preserving
    # following log lines and sibling JSON keys.
    cookie_trailing_cases = (
        (
            "COOKIE_TRAILING_SQ_NO_SEMI",
            "after_semi",
            "Cookie: sid=FirstSecret; 'SecondSecret', 'ThirdSecret'",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            None,
        ),
        (
            "COOKIE_TRAILING_SQ_NO_SEMI",
            "direct",
            "Cookie: sid='FirstSecret', 'SecondSecret'",
            ("FirstSecret", "SecondSecret"),
            None,
        ),
        (
            "COOKIE_TRAILING_DQ_NO_SEMI",
            "after_semi",
            'Cookie: sid=FirstSecret; "SecondSecret", "ThirdSecret"',
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            None,
        ),
        (
            "COOKIE_TRAILING_DQ_NO_SEMI",
            "direct",
            'Cookie: sid="FirstSecret", "SecondSecret"',
            ("FirstSecret", "SecondSecret"),
            None,
        ),
        (
            "COOKIE_TRAILING_SQ_BEFORE_NL",
            "newline",
            "Cookie: sid=FirstSecret; 'SecondSecret', 'ThirdSecret'\n"
            "INFO: done",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            "INFO: done",
        ),
        (
            "COOKIE_TRAILING_DQ_BEFORE_NL",
            "newline",
            'Cookie: sid=FirstSecret; "SecondSecret", "ThirdSecret"\n'
            "INFO: done",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            "INFO: done",
        ),
    )
    for (
        cookie_label,
        variant,
        cookie_payload,
        cookie_secrets,
        expected_tail,
    ) in cookie_trailing_cases:
      with self.subTest(
          cookie_trailing_quoted=cookie_label,
          variant=variant,
          mode="raw",
      ):
        raw_out = scrub_sensitive_text(cookie_payload)
        for secret in cookie_secrets:
          self.assertNotIn(secret, raw_out)
        if expected_tail is not None:
          self.assertIn(expected_tail, raw_out)
      with self.subTest(
          cookie_trailing_quoted=cookie_label,
          variant=variant,
          mode="json_585k",
      ):
        json_out = scrub_sensitive_text(
            json.dumps({"log": pad_info + cookie_payload})
        )
        for secret in cookie_secrets:
          self.assertNotIn(secret, json_out)
        parsed = json.loads(json_out)
        self.assertIn("log", parsed)
        if expected_tail is not None:
          self.assertIn(expected_tail, parsed["log"])

    with self.subTest(cookie_trailing_quoted="SIBLING_JSON_KEY_RAW"):
      sibling_raw = scrub_sensitive_text(
          '{"a": "Cookie: sid=FirstSecret; \'SecondSecret\'",'
          ' "b": "CARD_EXPIRED"}'
      )
      self.assertNotIn("FirstSecret", sibling_raw)
      self.assertNotIn("SecondSecret", sibling_raw)
      self.assertIn("CARD_EXPIRED", sibling_raw)
      self.assertEqual(json.loads(sibling_raw)["b"], "CARD_EXPIRED")

    with self.subTest(cookie_trailing_quoted="SIBLING_JSON_KEY_585K"):
      sibling_585k = scrub_sensitive_text(
          json.dumps(
              {
                  "a": pad_info + "Cookie: sid=FirstSecret; 'SecondSecret'",
                  "b": "CARD_EXPIRED",
              }
          )
      )
      self.assertNotIn("FirstSecret", sibling_585k)
      self.assertNotIn("SecondSecret", sibling_585k)
      self.assertEqual(json.loads(sibling_585k)["b"], "CARD_EXPIRED")

    # Backslash-escaped single-quoted secret values fail closed in >512 KiB
    # JSON while raw values still scrub and normal contractions stay intact.
    for bs_label, bs_payload, bs_secrets in (
        (
            "PW_BS1_SQ_VAL",
            r"password = \'FirstSecret\'; SecondSecret",
            ("FirstSecret", "SecondSecret"),
        ),
        (
            "PW_BS2_SQ_VAL_WITH_ITS",
            r"password = \\'it\'s_FirstSecret'",
            ("FirstSecret",),
        ),
        (
            "COOKIE_BS2_SQ_VAL_WITH_ITS",
            r"Cookie: sid=\\'it\'s_FirstSecret'; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
        ),
    ):
      with self.subTest(escaped_sq_585k=bs_label):
        bs_out = scrub_sensitive_text(
            json.dumps({"log": pad_info + bs_payload})
        )
        for secret in bs_secrets:
          self.assertNotIn(secret, bs_out)
        self.assertEqual(json.loads(bs_out)["log"], "[REDACTED]")

    for raw_label, raw_payload, raw_secrets in (
        (
            "PW_BS2_SQ_VAL_WITH_ITS_RAW",
            r"password = \\'it\'s_MySecretPassword'",
            ("MySecretPassword",),
        ),
        (
            "COOKIE_BS2_SQ_VAL_WITH_ITS_RAW",
            r"Cookie: sid=\\'it\'s_FirstSecret'; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
        ),
    ):
      with self.subTest(escaped_sq_raw=raw_label):
        raw_bs_out = scrub_sensitive_text(raw_payload)
        for secret in raw_secrets:
          self.assertNotIn(secret, raw_bs_out)

    with self.subTest(escaped_sq_585k="ENGLISH_CONTRACTION_PRESERVED"):
      contraction_out = scrub_sensitive_text(
          json.dumps({"log": pad_info + "note: it's ERROR: CARD_EXPIRED"})
      )
      self.assertIn("CARD_EXPIRED", json.loads(contraction_out)["log"])

    # Escaped tabs, spaced commas, trailing commas, and container closers in
    # Cookie continuations scrub across raw, small JSON, and >512 KiB JSON.
    for label, payload, secrets, preserved, check_raw in (
        (
            "TAB_BEFORE_SEMI",
            "Cookie: sid=FirstSecret\t; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
            False,
        ),
        (
            "SQ_TAB_NL",
            "Cookie: sid=FirstSecret; 'SecondSecret'\t\nINFO: done",
            ("FirstSecret", "SecondSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "SQ_SPACE_TAB_CRLF",
            "Cookie: sid=FirstSecret; 'SecondSecret' \t \r\nINFO: done",
            ("FirstSecret", "SecondSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "SQ_TAB_SEMI_OTHER",
            "Cookie: sid=FirstSecret; 'SecondSecret'\t; other=ThirdSecret",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            (),
            False,
        ),
        (
            "DQ_TAB_SEMI_OTHER",
            'Cookie: sid=FirstSecret; "SecondSecret"\t; other=ThirdSecret',
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            (),
            False,
        ),
        (
            "SEMI_TAB_SQ_NL",
            "Cookie: sid=FirstSecret;\t'SecondSecret'\nINFO: done",
            ("FirstSecret", "SecondSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "SQ_TRAILING_TAB",
            "Cookie: sid=FirstSecret; 'SecondSecret'\t",
            ("FirstSecret", "SecondSecret"),
            (),
            False,
        ),
        (
            "DQ_TRAILING_TAB",
            'Cookie: sid=FirstSecret; "SecondSecret"\t',
            ("FirstSecret", "SecondSecret"),
            (),
            False,
        ),
        (
            "SQ_COMMA_TAB_NL",
            (
                "Cookie: sid=FirstSecret; 'SecondSecret', "
                "'ThirdSecret'\t\nINFO: done"
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "DQ_COMMA_TAB_NL",
            (
                'Cookie: sid=FirstSecret; "SecondSecret", '
                '"ThirdSecret"\t\nINFO: done'
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "SQ_SPACED_COMMA_OTHER",
            (
                "Cookie: sid=FirstSecret; 'SecondSecret' , 'ThirdSecret'; "
                "other=FourthSecret"
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret", "FourthSecret"),
            (),
            True,
        ),
        (
            "DQ_SPACED_COMMA_OTHER",
            (
                'Cookie: sid=FirstSecret; "SecondSecret" , "ThirdSecret"; '
                "other=FourthSecret"
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret", "FourthSecret"),
            (),
            True,
        ),
        (
            "DQ_SPACED_COMMA_NL",
            (
                'Cookie: sid=FirstSecret; "SecondSecret" , '
                '"ThirdSecret"\nINFO: done'
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            ("INFO: done",),
            False,
        ),
        (
            "SQ_TAB_COMMA_NL",
            (
                "Cookie: sid=FirstSecret; 'SecondSecret'\t, "
                "'ThirdSecret'\nINFO: done"
            ),
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            ("INFO: done",),
            True,
        ),
        (
            "SPACED_COMMA_KV",
            "Cookie: sid=FirstSecret , other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "DQ_TRAILING_COMMA_NL",
            'Cookie: sid=FirstSecret; "SecondSecret",\nINFO: done',
            ("FirstSecret", "SecondSecret"),
            ("INFO: done",),
            True,
        ),
        (
            "SQ_TRAILING_COMMA_SPACE",
            "Cookie: sid=FirstSecret; 'SecondSecret', ",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
    ):
      modes = [("small_json", payload), ("585k_json", pad_info + payload)]
      if check_raw:
        with self.subTest(cookie_ws_comma=label, mode="raw"):
          raw_out = scrub_sensitive_text(payload)
          for secret in secrets:
            self.assertNotIn(secret, raw_out)
          for keep in preserved:
            self.assertIn(keep, raw_out)
      for mode_name, log_text in modes:
        with self.subTest(cookie_ws_comma=label, mode=mode_name):
          json_out = scrub_sensitive_text(json.dumps({"log": log_text}))
          for secret in secrets:
            self.assertNotIn(secret, json_out)
          decoded_log = json.loads(json_out)["log"]
          for keep in preserved:
            self.assertIn(keep, decoded_log)

    for wrap_label, wrap_payload, close_ch in (
        ("PAREN", "msg=(Cookie: sid=FirstSecret; 'SecondSecret')", ")"),
        ("BRACKET", "msg=[Cookie: sid=FirstSecret; 'SecondSecret']", "]"),
        ("BRACE", "msg={Cookie: sid=FirstSecret; 'SecondSecret'}", "}"),
    ):
      for mode_name, log_text in (
          ("small_json", wrap_payload),
          ("585k_json", pad_info + wrap_payload),
      ):
        with self.subTest(cookie_wrap_closer=wrap_label, mode=mode_name):
          wrap_out = scrub_sensitive_text(json.dumps({"log": log_text}))
          self.assertNotIn("FirstSecret", wrap_out)
          self.assertNotIn("SecondSecret", wrap_out)
          self.assertTrue(json.loads(wrap_out)["log"].endswith(close_ch))

    for ctrl_label, ctrl_payload, keep_text in (
        (
            "SEMI_PROSE",
            "Cookie: sid=FirstSecret; 'see docs' for info",
            "'see docs' for info",
        ),
        (
            "COMMA_PROSE",
            "Cookie: sid=FirstSecret, 'see docs' for info",
            "'see docs' for info",
        ),
        (
            "COMMA_SIBLING_KV",
            'Cookie: sid=FirstSecret, "status": "CARD_EXPIRED"',
            '"status": "CARD_EXPIRED"',
        ),
    ):
      with self.subTest(cookie_ctrl=ctrl_label, mode="raw"):
        ctrl_raw = scrub_sensitive_text(ctrl_payload)
        self.assertNotIn("FirstSecret", ctrl_raw)
        self.assertIn(keep_text, ctrl_raw)
      for mode_name, log_text in (
          ("small_json", ctrl_payload),
          ("585k_json", pad_info + ctrl_payload),
      ):
        with self.subTest(cookie_ctrl=ctrl_label, mode=mode_name):
          ctrl_out = scrub_sensitive_text(json.dumps({"log": log_text}))
          self.assertNotIn("FirstSecret", ctrl_out)
          self.assertIn(keep_text, json.loads(ctrl_out)["log"])

    with self.subTest(direct_kv_esc_dq="escaped_quote_odd_backslash"):
      from analytics.trajectory_extractor import _consume_sensitive_kv_value

      raw_esc_dq = r"\\'First\"Secret\\' tail"
      self.assertEqual(
          _consume_sensitive_kv_value(raw_esc_dq, 0, in_escaped_json=True),
          (len(r"\\'First\"Secret\\'"), r"\\'[REDACTED]\\'"),
      )

    cookie_sep_and_bs_groups = [
        (
            "cookie_comma_semi",
            [
                (
                    "SQ_COMMA_SEMI",
                    "Cookie: sid=FirstSecret; 'SecondSecret',;"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondSecret", "ThirdSecret"),
                    (),
                ),
                (
                    "SQ_COMMA_TAB_SEMI",
                    "Cookie: sid=FirstSecret; 'SecondSecret',\t;"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondSecret", "ThirdSecret"),
                    (),
                ),
                (
                    "PAIR_COMMA_SEMI",
                    "Cookie: sid='FirstSecret',; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "TAB_COMMA_TAB_SEMI",
                    "Cookie: sid=FirstSecret\t,\t; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "DOUBLE_COMMA_PAIR",
                    "Cookie: sid=FirstSecret,, other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SPACED_DOUBLE_COMMA_QUOTED",
                    "Cookie: sid=FirstSecret; 'SecondSecret', ,"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondSecret", "ThirdSecret"),
                    (),
                ),
                (
                    "COMMA_SP_COMMA_SEMI",
                    "Cookie: sid=FirstSecret, ,; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
            ],
        ),
        (
            "cookie_trailing_bs",
            [
                (
                    "SQ_TRAILING_BS",
                    "Cookie: sid=FirstSecret; 'SecondSecret'\\",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SQ_TRAILING_COMMA_BS",
                    "Cookie: sid=FirstSecret; 'SecondSecret',\\",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SQ_TRAILING_BS_SP_NL",
                    "Cookie: sid=FirstSecret; 'SecondSecret'\\ \nINFO: done",
                    ("FirstSecret", "SecondSecret"),
                    ("INFO: done",),
                ),
                (
                    "SQ_TRAILING_BS_SEMI_OTHER",
                    "Cookie: sid=FirstSecret; 'SecondSecret'\\;"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondSecret", "ThirdSecret"),
                    (),
                ),
                (
                    "SQ_TRAILING_COMMA_BS_SEMI",
                    "Cookie: sid=FirstSecret; 'SecondSecret',\\;"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondSecret", "ThirdSecret"),
                    (),
                ),
                (
                    "SQ_TRAILING_BS_PAREN",
                    "msg=(Cookie: sid=FirstSecret; 'SecondSecret'\\)",
                    ("FirstSecret", "SecondSecret"),
                    (")",),
                ),
                (
                    "SQ_TRAILING_DOUBLE_BS",
                    "Cookie: sid=FirstSecret; 'SecondSecret'\\\\",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
            ],
        ),
        (
            "cookie_comma_semi_bs_ctrl",
            [
                (
                    "COMMA_SEMI_PROSE",
                    "Cookie: sid=FirstSecret,; 'see docs' for info",
                    ("FirstSecret",),
                    ("'see docs' for info",),
                ),
                (
                    "TRAILING_BS_PROSE",
                    "Cookie: sid=FirstSecret; 'see docs'\\ note",
                    ("FirstSecret",),
                    ("'see docs'\\", "note"),
                ),
            ],
        ),
    ]
    for group_key, cases in cookie_sep_and_bs_groups:
      for label, text, secrets, kept in cases:
        for mode in ("raw", "small_json", "585k_json"):
          with self.subTest(**{group_key: f"{label}_{mode}"}):
            if mode == "raw":
              out = scrub_sensitive_text(text)
              for secret in secrets:
                self.assertNotIn(secret, out)
              for keep in kept:
                self.assertIn(keep, out)
            else:
              log_text = text if mode == "small_json" else pad_info + text
              payload = json.dumps({"log": log_text, "status": "CARD_EXPIRED"})
              out = scrub_sensitive_text(payload)
              for secret in secrets:
                self.assertNotIn(secret, out)
              decoded = json.loads(out)
              self.assertEqual(decoded["status"], "CARD_EXPIRED")
              for keep in kept:
                self.assertIn(keep, decoded["log"])

    cookie_mixed_sep_groups = (
        (
            "cookie_semi_comma_bs",
            (
                (
                    "SEMI_COMMA_PAIR",
                    "Cookie: sid=FirstSecret; , other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "COMMA_SEMI_COMMA_PAIR",
                    "Cookie: sid=FirstSecret,; , other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "BS_SEMI_COMMA_PAIR",
                    "Cookie: sid=FirstSecret\\; , other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SEMI_COMMA_QUOTED",
                    "Cookie: sid='FirstSecret'; , 'SecondSecret'",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "COMMA_SEMI_COMMA_QUOTED",
                    "Cookie: sid='FirstSecret',; , 'SecondSecret'",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SET_COOKIE_SEMI_COMMA",
                    "Set-Cookie: sid=FirstSecret; , Path=/; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SQ_PAIR_SINGLE_BS_COMMA",
                    "Cookie: sid='FirstSecret'\\, other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SQ_PAIR_DOUBLE_BS_COMMA",
                    "Cookie: sid='FirstSecret'\\\\, other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "PAIR_COMMA_SINGLE_BS_COMMA",
                    "Cookie: sid=FirstSecret, \\, other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "PAIR_COMMA_DOUBLE_BS_COMMA",
                    "Cookie: sid=FirstSecret, \\\\, other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "CONT_SINGLE_BS_COMMA",
                    "Cookie: sid='FirstSecret', 'SecondCont'\\,"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondCont", "ThirdSecret"),
                    (),
                ),
                (
                    "CONT_DOUBLE_BS_COMMA",
                    "Cookie: sid='FirstSecret', 'SecondCont'\\\\,"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondCont", "ThirdSecret"),
                    (),
                ),
                (
                    "CONT_COMMA_SINGLE_BS_COMMA",
                    "Cookie: sid='FirstSecret', 'SecondCont', \\,"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondCont", "ThirdSecret"),
                    (),
                ),
                (
                    "CONT_COMMA_DOUBLE_BS_COMMA",
                    "Cookie: sid='FirstSecret', 'SecondCont', \\\\,"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondCont", "ThirdSecret"),
                    (),
                ),
                (
                    "SQ_PAIR_DOUBLE_BS_COMMA_CONT",
                    "Cookie: sid='FirstSecret'\\\\, 'SecondCont'",
                    ("FirstSecret", "SecondCont"),
                    (),
                ),
                (
                    "CONT_CHAINED_BS_SEMI",
                    "Cookie: sid='FirstSecret', 'SecondCont'\\ \\;"
                    " other=ThirdSecret",
                    ("FirstSecret", "SecondCont", "ThirdSecret"),
                    (),
                ),
                (
                    "SEMI_CHAINED_BS_SEMI",
                    "Cookie: sid=FirstSecret; \\ \\; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SP_CHAINED_BS_SEMI",
                    "Cookie: sid=FirstSecret \\ \\; other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SEMI_BS_PAIR",
                    "Cookie: sid=FirstSecret; \\ other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "COMMA_BS_PAIR",
                    "Cookie: sid=FirstSecret, \\ other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SEMI_COMMA_BS_PAIR",
                    "Cookie: sid=FirstSecret; , \\ other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SET_COOKIE_EXT_FLAG_BS_COMMA",
                    "Set-Cookie: sid=FirstSecret; CustomExtFlag\\,"
                    " other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "SET_COOKIE_EXT_FLAG_SEMI_COMMA",
                    "Set-Cookie: sid=FirstSecret; CustomExtFlag; ,"
                    " other=SecondSecret",
                    ("FirstSecret", "SecondSecret"),
                    (),
                ),
                (
                    "LEAD_CONT_SEMI_COMMA",
                    'Cookie: {"error":"CARD_EXPIRED"}; , sid=SecondSecret',
                    ("SecondSecret",),
                    ("CARD_EXPIRED",),
                ),
                (
                    "CHAINED_BS_NL",
                    "Cookie: sid=FirstSecret; 'SecondSecret'\\ \\ \n"
                    "INFO: done",
                    ("FirstSecret", "SecondSecret"),
                    ("INFO: done",),
                ),
            ),
        ),
        (
            "cookie_semi_comma_bs_ctrl",
            (
                (
                    "CTRL_SEMI_COMMA_DIAG",
                    "Cookie: sid=FirstSecret; , error=CARD_EXPIRED",
                    ("FirstSecret",),
                    ("CARD_EXPIRED",),
                ),
                (
                    "CTRL_COMMA_SEMI_COMMA_DIAG",
                    "Cookie: sid=FirstSecret,; , ok CARD_EXPIRED\nINFO: done",
                    ("FirstSecret",),
                    ("CARD_EXPIRED", "INFO: done"),
                ),
                (
                    "CTRL_SEMI_COMMA_PROSE",
                    "Cookie: sid=FirstSecret; , 'see docs' for info",
                    ("FirstSecret",),
                    ("'see docs' for info",),
                ),
                (
                    "CTRL_SEMI_BS_PROSE",
                    "Cookie: sid=FirstSecret; \\ 'see docs' for info",
                    ("FirstSecret",),
                    ("\\ 'see docs' for info",),
                ),
            ),
        ),
    )
    pad_585k_mixed = "INFO: ok\n" * 65000
    for group_name, group_cases in cookie_mixed_sep_groups:
      for label, text, secrets, kept in group_cases:
        for mode in ("raw", "small_json", "585k_json"):
          with self.subTest(
              cookie_mixed_sep_group=group_name,
              cookie_mixed_sep=label,
              mode=mode,
          ):
            if mode == "raw":
              out = scrub_sensitive_text(text)
              for secret in secrets:
                self.assertNotIn(secret, out)
              for keep in kept:
                self.assertIn(keep, out)
            else:
              prefix = pad_585k_mixed if mode == "585k_json" else ""
              payload = json.dumps(
                  {
                      "log": prefix + text,
                      "status": "CARD_EXPIRED",
                  }
              )
              out = scrub_sensitive_text(payload)
              for secret in secrets:
                self.assertNotIn(secret, out)
              decoded = json.loads(out)
              self.assertEqual(decoded["status"], "CARD_EXPIRED")
              for keep in kept:
                self.assertIn(keep, decoded["log"])

    with self.subTest(cookie_mixed_sep_scale="4k_interleaved"):
      payload = json.dumps(
          {
              "log": (
                  pad_info
                  + "Cookie: sid=FirstSecret"
                  + ("; \\ , \\ 'SecondCont'" * 2000)
                  + "; other=ThirdSecret"
              ),
              "status": "CARD_EXPIRED",
          }
      )
      out, dt_scale = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      for secret in ("FirstSecret", "SecondCont", "ThirdSecret"):
        self.assertNotIn(secret, out)
      self.assertEqual(json.loads(out)["status"], "CARD_EXPIRED")
      self.assertLess(dt_scale, 2.5)

    pad_585k = ("INFO: " + ("x" * 70) + "\n") * 7600

    cookie_leading_sep_cases = (
        (
            "LEAD_BS_SEMI",
            "Cookie: \\; sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_SEMI",
            "Cookie: \\\\; sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_SC_BS_SEMI",
            "Set-Cookie: \\; sid=FirstSecret; Path=/; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_SC_DBL_BS_SEMI",
            "Set-Cookie: \\\\; sid=FirstSecret; Path=/; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_SP_SEMI",
            "Cookie: \\\\ ; sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_SEMI_DBL_BS_SEMI",
            "Cookie: ; \\\\; sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_COMMA",
            "Cookie: \\, sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_COMMA",
            "Cookie: \\\\, sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_COMMA_SEMI",
            "Cookie: ,; sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_SEMI_COMMA",
            "Cookie: ; , sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_SP",
            "Cookie: \\\\ sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SP",
            "Cookie: \\ sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_SEMI_DBL_BS_SP",
            "Cookie: ; \\\\ sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "CTRL_LEAD_BARE_COMMA_KV",
            "cookie=, page=2",
            (),
            ("cookie=, page=2",),
        ),
        (
            "CTRL_LEAD_BARE_COMMA_HDR",
            "Cookie: , page=2",
            (),
            ("Cookie: , page=2",),
        ),
    )

    for label, text, secrets, kept in cookie_leading_sep_cases:
      variants = (
          ("raw", text),
          ("small_json", json.dumps({"log": text, "status": "CARD_EXPIRED"})),
          (
              "585k_json",
              json.dumps({"log": pad_585k + text, "status": "CARD_EXPIRED"}),
          ),
      )
      for mode, payload in variants:
        with self.subTest(cookie_leading_sep=label, mode=mode):
          out = scrub_sensitive_text(payload)
          for secret in secrets:
            self.assertNotIn(secret, out)
          if mode == "raw":
            decoded = out
          else:
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["log"]
          for keep in kept:
            self.assertIn(keep, decoded)

    post2048_items = [f"item_{i}" for i in range(2060)]
    cookie_odd_bs_tab_and_bare_comma_cases = (
        (
            "SC_HTTPONLY_BS_TAB_SEMI",
            "Set-Cookie: sid=FirstSecret; HttpOnly\\\t; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            (),
        ),
        (
            "COOKIE_CARD_BS_TAB_SEMI",
            "Cookie: sid=FirstSecret; CARD_EXPIRED\\\t; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "COOKIE_CARD_DBL_BS_TAB_SEMI",
            "Cookie: sid=FirstSecret; CARD_EXPIRED\\\\\t; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "COOKIE_SQ_BS_TAB_NL",
            "Cookie: sid=FirstSecret; 'SecondSecret'\\\t\nINFO: done",
            ("FirstSecret", "SecondSecret"),
            ("INFO: done",),
        ),
        (
            "COOKIE_SQ_BS_TAB_SEMI",
            "Cookie: sid=FirstSecret; 'SecondSecret'\\\t; other=ThirdSecret",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            (),
        ),
        (
            "BARE_COMMA_BS_SP_PAIR",
            "Cookie: sid=FirstSecret,\\ other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "BARE_COMMA_DBL_BS_SP_PAIR",
            "Cookie: sid=FirstSecret,\\\\ other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "BARE_COMMA_BS_TAB_PAIR",
            "Cookie: sid=FirstSecret,\\\tother=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "BARE_COMMA_BS_SP_CONT",
            "Cookie: sid=FirstSecret,\\ 'SecondCont'; other=ThirdSecret",
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            (),
        ),
        (
            "BARE_COMMA_BS_SP_PROSE",
            "Cookie: sid=FirstSecret,\\ 'see docs' for info",
            ("FirstSecret",),
            (",\\ 'see docs' for info",),
        ),
    )

    for label, text, secrets, kept in cookie_odd_bs_tab_and_bare_comma_cases:
      variants = (
          ("raw", text),
          ("small_json", json.dumps({"log": text, "status": "CARD_EXPIRED"})),
          (
              "585k_json",
              json.dumps({"log": pad_585k + text, "status": "CARD_EXPIRED"}),
          ),
          (
              "post2048_json",
              json.dumps(
                  {
                      "items": [*post2048_items, text],
                      "status": "CARD_EXPIRED",
                  }
              ),
          ),
      )
      for mode, payload in variants:
        with self.subTest(cookie_odd_bs_tab_and_bare_comma=label, mode=mode):
          out = scrub_sensitive_text(payload)
          for secret in secrets:
            self.assertNotIn(secret, out)
          if mode == "raw":
            decoded = out
          elif mode == "post2048_json":
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["items"][-1]
          else:
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["log"]
          for keep in kept:
            self.assertIn(keep, decoded)

    with self.subTest(cookie_raw_nl_boundary="kv_after_escaped_nl"):
      out = scrub_sensitive_text(
          r"Cookie: sid=FirstSecret; \nerror=CARD_EXPIRED"
      )
      self.assertEqual(out, r"Cookie: [REDACTED]; \nerror=CARD_EXPIRED")

    with self.subTest(cookie_raw_nl_boundary="bracketed_token_escaped_nl"):
      out = scrub_sensitive_text(r"Cookie: [CARD_EXPIRED]; \nphase=init_ok")
      self.assertEqual(out, r"Cookie: [REDACTED]; \nphase=init_ok")

    cookie_diag_bs_and_lead_quoted_cases = (
        (
            "COMMA_DIAG_SP",
            "Cookie: sid=FirstSecret, CARD_EXPIRED\\ ; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "COMMA_DIAG_TAB",
            "Cookie: sid=FirstSecret, CARD_EXPIRED\\\t; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "CONT_DIAG_SP",
            (
                "Cookie: sid=FirstSecret; 'SecondCont', CARD_EXPIRED\\ ;"
                " other=ThirdSecret"
            ),
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "CONT_DIAG_TAB",
            (
                "Cookie: sid=FirstSecret; 'SecondCont', CARD_EXPIRED\\\t;"
                " other=ThirdSecret"
            ),
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "SC_FLAG_DIAG_SP",
            (
                "Set-Cookie: sid=FirstSecret; myflag, CARD_EXPIRED\\ ;"
                " other=ThirdSecret"
            ),
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "SC_FLAG_DIAG_TAB",
            (
                "Set-Cookie: sid=FirstSecret; myflag, CARD_EXPIRED\\\t;"
                " other=ThirdSecret"
            ),
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "LEAD_DIAG_SP",
            "Cookie: \\ CARD_EXPIRED\\ ; sid=FirstSecret",
            ("FirstSecret",),
            ("CARD_EXPIRED",),
        ),
        (
            "BARE_COMMA_BS_SP_BS_DIAG",
            "Cookie: sid=FirstSecret,\\ \\CARD_EXPIRED; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "BARE_COMMA_BS_SP_BS_PAREN_DIAG",
            "Cookie: sid=FirstSecret,\\ \\(CARD_EXPIRED); other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("(CARD_EXPIRED)",),
        ),
        (
            "BARE_COMMA_BS_TAB_DBL_BS_DIAG",
            "Cookie: sid=FirstSecret,\\\t\\\\CARD_EXPIRED; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "BARE_COMMA_BS_DIAG",
            "Cookie: sid=FirstSecret,\\CARD_EXPIRED; other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "BARE_COMMA_BS_PAREN_DIAG",
            "Cookie: sid=FirstSecret,\\(CARD_EXPIRED); other=ThirdSecret",
            ("FirstSecret", "ThirdSecret"),
            ("(CARD_EXPIRED)",),
        ),
        (
            "BARE_COMMA_DBL_BS_BRACK_TOKEN",
            "Cookie: sid=abc,\\\\[token=SecretVal]; other=SecondSecret",
            ("SecretVal", "SecondSecret"),
            (),
        ),
        (
            "BARE_COMMA_DBL_BS_BRACK_CARD",
            "Cookie: sid=abc,\\\\[CARD_EXPIRED]; other=SecondSecret",
            ("SecondSecret",),
            ("[CARD_EXPIRED]",),
        ),
        (
            "BARE_COMMA_DBL_BS_JSON_CARD",
            'Cookie: sid=abc,\\\\{"status":"CARD_EXPIRED"}; other=SecondSecret',
            ("SecondSecret",),
            ('{"status":"CARD_EXPIRED"}',),
        ),
        (
            "BARE_COMMA_DBL_BS_PAREN_NOTE",
            "Cookie: sid=abc,\\\\(note=ok); other=SecondSecret",
            ("SecondSecret",),
            (),
        ),
        (
            "COMMA_DQ_CONT",
            'Cookie: sid=FirstSecret,"SecondCont"; other=ThirdSecret',
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            (),
        ),
        (
            "CTRL_COMMA_DQ_PROSE",
            'Cookie: sid=FirstSecret,"see docs" for info',
            ("FirstSecret",),
            ('"see docs" for info',),
        ),
        (
            "CTRL_TRAILING_PLAIN_BRACK",
            "Cookie: sid=abc,\\\\[plain prose]; tail",
            (),
            ("[plain prose]", "tail"),
        ),
        (
            "LEAD_BS_SEMI_DQ",
            'Cookie: \\; "FirstSecret"; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_SEMI_DQ",
            'Cookie: \\\\; "FirstSecret"; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SEMI_SQ",
            "Cookie: \\; 'FirstSecret'; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DBL_BS_SP_SQ",
            "Cookie: \\\\ 'FirstSecret'; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SP_DQ",
            'Cookie: \\ "FirstSecret"; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SEMI_DQ_ONLY",
            'Cookie: \\; "FirstSecret"',
            ("FirstSecret",),
            (),
        ),
        (
            "LEAD_TAB_DQ",
            'Cookie: \t"FirstSecret"; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_COMMA_SP_BS_COMMA",
            "Cookie: , \\, sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_COMMA_SP_DBL_BS_COMMA",
            "Cookie: , \\\\, sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SEMI_DIAG_ONLY",
            "Cookie: \\; CARD_EXPIRED",
            (),
            ("CARD_EXPIRED",),
        ),
        (
            "LEAD_BS_SEMI_DIAG_PAIR",
            "Cookie: \\; CARD_EXPIRED; sid=FirstSecret",
            ("FirstSecret",),
            ("CARD_EXPIRED",),
        ),
        (
            "CTRL_LEAD_BS_SEMI_DQ_PROSE",
            'Cookie: \\; "see docs" for info',
            (),
            ('"see docs" for info',),
        ),
        (
            "CTRL_LEAD_DBL_BS_SP_DQ_PROSE",
            'Cookie: \\\\ "see docs" for info',
            (),
            ('"see docs" for info',),
        ),
        (
            "CTRL_LEAD_BARE_COMMA_OTHER",
            "Cookie: , other=SecondSecret",
            (),
            ("Cookie: , other=SecondSecret",),
        ),
        (
            "CTRL_SINGLE_DIAG",
            "Cookie: CARD_EXPIRED",
            (),
            ("CARD_EXPIRED",),
        ),
    )
    for name, text, secrets, kept in cookie_diag_bs_and_lead_quoted_cases:
      mode_payloads = (
          ("raw", text),
          ("small_json", json.dumps({"status": "CARD_EXPIRED", "msg": text})),
          (
              "585k_json",
              json.dumps(
                  {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
              ),
          ),
          (
              "post2048_json",
              json.dumps(
                  {
                      "status": "CARD_EXPIRED",
                      "items": [*post2048_items, text],
                  }
              ),
          ),
      )
      for mode, payload in mode_payloads:
        with self.subTest(cookie_diag_bs_case=name, mode=mode):
          out = scrub_sensitive_text(payload)
          for secret in secrets:
            self.assertNotIn(secret, out)
          if mode == "raw":
            decoded = out
          else:
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = (
                parsed["items"][-1]
                if mode == "post2048_json"
                else parsed["msg"]
            )
          for keep in kept:
            self.assertIn(keep, decoded)

    cookie_diag_bs_scale_cases = (
        ("comma_dbl_bs_word", r",\\foo", True),
        ("comma_bs_brack", r", \[x]", False),
        ("comma_dbl_bs_brack", r", \\[x]", False),
        ("comma_bs_card", r", \ \CARD_EXPIRED", True),
    )
    for case_name, chunk, expect_redacted in cookie_diag_bs_scale_cases:
      with self.subTest(cookie_diag_bs_scale=case_name):
        text = "Cookie: sid=a" + chunk * 4000 + "; other=FirstSecret"
        payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(json.loads(out)["status"], "CARD_EXPIRED")
        if expect_redacted:
          self.assertNotIn("FirstSecret", out)
        else:
          self.assertIn("FirstSecret", out)

    cookie_quoted_comma_diag_and_container_cases = (
        (
            "DQ_COMMA_OTHER",
            'Cookie: "FirstSecret", other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "SQ_COMMA_OTHER",
            "Cookie: 'FirstSecret', other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "DQ_COMMA_CARD_OTHER",
            'Cookie: "FirstSecret", CARD_EXPIRED; other=ThirdSecret',
            ("FirstSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "DQ_COMMA_DQ_OTHER",
            'Cookie: "FirstSecret", "SecondCont"; other=ThirdSecret',
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            (),
        ),
        (
            "LEAD_BS_SEMI_DQ_COMMA_CARD",
            r'Cookie: \; "FirstSecret", CARD_EXPIRED\ ; other=Beta0',
            ("FirstSecret", "Beta0"),
            ("CARD_EXPIRED",),
        ),
        (
            "LEAD_BS_SEMI_DQ_COMMA_OTHER",
            r'Cookie: \; "FirstSecret", other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_BS_SEMI_SQ_COMMA_OTHER",
            r"Cookie: \; 'FirstSecret', other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "SC_DQ_COMMA_OTHER",
            'Set-Cookie: "FirstSecret", other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "CTRL_INVALID_COMMA_CARD",
            "Cookie: invalid, status=CARD_EXPIRED",
            (),
            ("status=CARD_EXPIRED",),
        ),
        (
            "CARD_SEMI_SQ_OTHER",
            "Cookie: CARD_EXPIRED; 'SecondSecret'; other=ThirdSecret",
            ("SecondSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "CARD_SEMI_DQ_OTHER",
            'Cookie: CARD_EXPIRED; "SecondSecret"; other=ThirdSecret',
            ("SecondSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "CARD_COMMA_SQ_OTHER",
            "Cookie: CARD_EXPIRED, 'SecondSecret'; other=ThirdSecret",
            ("SecondSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "CARD_COMMA_DQ_OTHER",
            'Cookie: CARD_EXPIRED, "SecondSecret", other=ThirdSecret',
            ("SecondSecret", "ThirdSecret"),
            ("CARD_EXPIRED",),
        ),
        (
            "BRACK_CARD_SEMI_DQ_OTHER",
            'Cookie: [CARD_EXPIRED]; "SecondSecret"; other=ThirdSecret',
            ("SecondSecret", "ThirdSecret"),
            ("[CARD_EXPIRED]",),
        ),
        (
            "BRACK_CARD_SEMI_SQ_OTHER",
            "Cookie: [CARD_EXPIRED]; 'SecondSecret'; other=ThirdSecret",
            ("SecondSecret", "ThirdSecret"),
            ("[CARD_EXPIRED]",),
        ),
        (
            "PAREN_CARD_SEMI_SQ_OTHER",
            "Cookie: (CARD_EXPIRED); 'SecondSecret'; other=ThirdSecret",
            ("SecondSecret", "ThirdSecret"),
            ("(CARD_EXPIRED)",),
        ),
        (
            "PAREN_CARD_SEMI_DQ_OTHER",
            'Cookie: (CARD_EXPIRED); "SecondSecret"; other=ThirdSecret',
            ("SecondSecret", "ThirdSecret"),
            ("(CARD_EXPIRED)",),
        ),
        (
            "CTRL_CARD_PROSE",
            "Cookie: CARD_EXPIRED; 'see docs' for info",
            (),
            ("CARD_EXPIRED; 'see docs' for info",),
        ),
        (
            "CTRL_BRACK_CARD_PROSE",
            "Cookie: [CARD_EXPIRED]; 'see docs' for info",
            (),
            ("'see docs' for info",),
        ),
        (
            "SC_DQ_HTTPONLY_OTHER",
            'Set-Cookie: "FirstSecret"; HttpOnly; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "SC_SQ_HTTPONLY_OTHER",
            "Set-Cookie: 'FirstSecret'; HttpOnly; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "SC_DQ_DISCARD_OTHER",
            'Set-Cookie: "FirstSecret"; Discard; other=SecondSecret',
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "SC_DQ_FLAG_COMMA_SQ_OTHER",
            "Set-Cookie: \"FirstSecret\"; myflag, 'SecondSecret';"
            " other=ThirdSecret",
            ("FirstSecret", "SecondSecret", "ThirdSecret"),
            (),
        ),
        (
            "CTRL_SC_PROSE",
            'Set-Cookie: "see docs" for info',
            (),
            (" for info",),
        ),
        (
            "RAW_ESC_DQ_OTHER",
            r"Cookie: \"FirstSecret\"; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_BRACK",
            r"Cookie: sid=abc,\\[raw_unclosed; other=SecondSecret",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_BRACE",
            r"Cookie: sid=abc,\\{raw_unclosed; other=SecondSecret",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_PAREN",
            r"Cookie: sid=abc,\\(raw_unclosed; other=SecondSecret",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "CLOSED_OK_MULTI",
            r"Cookie: sid=a,\\[ok],a,\\[ok],other=Secret",
            ("Secret",),
            (),
        ),
        (
            "UNCLOSED_DQ_SEMI",
            'Cookie: sid=abc,"unclosed; other=SecondSecret',
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_SQ_SEMI",
            "Cookie: sid=abc,'unclosed; other=SecondSecret",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_ESC_DQ_SEMI",
            r"Cookie: sid=abc,\"unclosed; other=SecondSecret",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "LEAD_COMMA_SP_DBL_BS_SP",
            r"Cookie: , \\ sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "LEAD_COMMA_BS_SP",
            r"Cookie: ,\ sid=FirstSecret; other=SecondSecret",
            ("FirstSecret", "SecondSecret"),
            (),
        ),
        (
            "CTRL_LEAD_COMMA_PROSE",
            r"Cookie: , \\ prose without eq",
            (),
            ("prose without eq",),
        ),
    )
    for (
        case_name,
        text,
        secrets,
        kept,
    ) in cookie_quoted_comma_diag_and_container_cases:
      mode_payloads = (
          ("raw", text, False),
          (
              "small_json",
              json.dumps({"status": "CARD_EXPIRED", "msg": text}),
              True,
          ),
          (
              "585k_json",
              json.dumps(
                  {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
              ),
              True,
          ),
          (
              "post2048_json",
              json.dumps(
                  {
                      "status": "CARD_EXPIRED",
                      "items": post2048_items,
                      "msg": text,
                  }
              ),
              True,
          ),
      )
      for mode_name, payload, is_json in mode_payloads:
        with self.subTest(
            cookie_quoted_comma_diag=case_name,
            mode=mode_name,
        ):
          out = scrub_sensitive_text(payload)
          for secret in secrets:
            self.assertNotIn(secret, out)
          if is_json:
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["msg"]
          else:
            decoded = out
          for keep in kept:
            self.assertIn(keep, decoded)

    cookie_unclosed_comma_scale_cases = (
        (
            "quoted_comma_chain",
            r'Cookie: \; "FirstSecret", ',
            r'"x", ',
            False,
        ),
        (
            "comma_bs_unclosed_brack",
            "Cookie: sid=a",
            r",\\[raw_unclosed",
            False,
        ),
        (
            "comma_bs_unclosed_dq_585k",
            "Cookie: sid=a",
            r",\"unclosed",
            True,
        ),
        (
            "comma_bs_closed_ok",
            "Cookie: sid=a",
            r",\\[ok]",
            False,
        ),
    )
    for (
        case_name,
        prefix,
        chunk,
        wrap_585k,
    ) in cookie_unclosed_comma_scale_cases:
      with self.subTest(cookie_unclosed_comma_scale=case_name):
        text = prefix + chunk * 4000 + "; other=FirstSecret"
        if wrap_585k:
          obj = {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
        else:
          obj = {"status": "CARD_EXPIRED", "msg": text}
        payload = json.dumps(obj)
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(json.loads(out)["status"], "CARD_EXPIRED")
        self.assertNotIn("FirstSecret", out)

    cookie_boundary_container_and_flag_cases = (
        (
            "BARE_DQ_SP_STATUS",
            'Cookie: sid=FirstSecret" status=CARD_EXPIRED',
            'Cookie: [REDACTED]" status=CARD_EXPIRED',
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "BARE_DQ_COMMA_STATUS",
            'Cookie: sid=FirstSecret", status=CARD_EXPIRED',
            'Cookie: [REDACTED]", status=CARD_EXPIRED',
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "BARE_DQ_COMMA_JSON_STATUS",
            'Cookie: sid=FirstSecret", "status": "CARD_EXPIRED"',
            'Cookie: [REDACTED]", "status": "CARD_EXPIRED"',
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "BARE_DQ_ATTACH_STATUS",
            'Cookie: sid=abc"status=CARD_EXPIRED"',
            'Cookie: [REDACTED]"status=CARD_EXPIRED"',
            ("abc",),
            (),
            True,
        ),
        (
            "BARE_DQ_COLON_JSON",
            'Cookie: sid=abc"status":"CARD_EXPIRED"',
            'Cookie: [REDACTED]"status":"CARD_EXPIRED"',
            ("abc",),
            (),
            True,
        ),
        (
            "BARE_DQ_ATTACH_CARD",
            'Cookie: sid=abc"CARD_EXPIRED',
            'Cookie: [REDACTED]"CARD_EXPIRED',
            ("abc",),
            (),
            True,
        ),
        (
            "STRUCT_PREFS_JSON",
            'Cookie: prefs={"a":"Secret1","b":"Secret2"}, other=Secret3',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2", "Secret3"),
            (),
            True,
        ),
        (
            "STRUCT_PREFS_PSEUDO_JSON",
            "Cookie: prefs={a:Secret1,b:Secret2}, other=Secret3",
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2", "Secret3"),
            (),
            True,
        ),
        (
            "STRUCT_PREFS_JSON_SP",
            'Cookie: prefs={"a": "Secret1"}, other=Secret2',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "STRUCT_ITEMS_LIST",
            'Cookie: items=["Secret1","Secret2"], other=Secret3',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2", "Secret3"),
            (),
            True,
        ),
        (
            "BARE_COMMA_BRACK_EQ",
            "Cookie: sid=abc,[other=SecondSecret",
            None,
            ("abc", "SecondSecret"),
            (),
            True,
        ),
        (
            "BARE_COMMA_BS_BRACK_EQ",
            r"Cookie: sid=abc,\\[other=SecondSecret",
            None,
            ("abc", "SecondSecret"),
            (),
            False,
        ),
        (
            "BARE_COMMA_BS_BRACK_KV",
            r"Cookie: sid=abc,\\[k=SecretValue]",
            None,
            ("abc", "SecretValue"),
            (),
            False,
        ),
        (
            "BARE_COMMA_1BS_BRACK_SECRET",
            r"Cookie: sid=abc,\[SecretValue]",
            "Cookie: [REDACTED]",
            ("abc", "SecretValue"),
            (),
            False,
        ),
        (
            "BARE_COMMA_BRACK_CARD",
            "Cookie: sid=FirstSecret,[CARD_EXPIRED]; other=SecondSecret",
            "Cookie: [REDACTED],[CARD_EXPIRED]; [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "BARE_COMMA_BRACE_CARD",
            "Cookie: sid=FirstSecret,{CARD_EXPIRED}; other=SecondSecret",
            "Cookie: [REDACTED],{CARD_EXPIRED}; [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "BARE_COMMA_PAREN_CARD",
            "Cookie: sid=FirstSecret,(CARD_EXPIRED); other=SecondSecret",
            "Cookie: [REDACTED],(CARD_EXPIRED); [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "CTRL_SEE_DOCS_URL",
            'Cookie: sid=FirstSecret,"see docs" (http://example)',
            'Cookie: [REDACTED],"see docs" (http://example)',
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "CTRL_SEE_DOCS_SQ_STATUS",
            "Cookie: sid=FirstSecret,'see docs' for info; status=CARD_EXPIRED",
            "Cookie: [REDACTED],'see docs' for info; status=CARD_EXPIRED",
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "QUOTED_COMMA_DQ_CARD",
            'Cookie: sid=abc, "CARD_EXPIRED"',
            'Cookie: [REDACTED], "CARD_EXPIRED"',
            ("abc",),
            (),
            True,
        ),
        (
            "QUOTED_SEMI_DQ_CARD",
            'Cookie: sid=abc; "CARD_EXPIRED"',
            'Cookie: [REDACTED]; "CARD_EXPIRED"',
            ("abc",),
            (),
            True,
        ),
        (
            "QUOTED_COMMA_SQ_CARD",
            "Cookie: sid=abc, 'CARD_EXPIRED'",
            "Cookie: [REDACTED], 'CARD_EXPIRED'",
            ("abc",),
            (),
            True,
        ),
        (
            "QUOTED_SEMI_SQ_CARD",
            "Cookie: sid=abc; 'CARD_EXPIRED'",
            "Cookie: [REDACTED]; 'CARD_EXPIRED'",
            ("abc",),
            (),
            True,
        ),
        (
            "QUOTED_SEMI_ERR_CARD",
            'Cookie: sid=abc; "error: CARD_EXPIRED"',
            'Cookie: [REDACTED]; "error: CARD_EXPIRED"',
            ("abc",),
            (),
            True,
        ),
        (
            "QUOTED_SEMI_DQ_CARD_OTHER",
            'Cookie: sid=abc; "CARD_EXPIRED"; other=SecondSecret',
            'Cookie: [REDACTED]; "CARD_EXPIRED"; [REDACTED]',
            ("abc", "SecondSecret"),
            (),
            True,
        ),
        (
            "CTRL_COMMA_SEE_DOCS_INFO_SQ",
            "Cookie: sid=FirstSecret,'see docs'; INFO: done",
            "Cookie: [REDACTED],'see docs'; INFO: done",
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "CTRL_COMMA_SEE_DOCS_INFO_DQ",
            'Cookie: sid=FirstSecret,"see docs"; INFO: done',
            'Cookie: [REDACTED],"see docs"; INFO: done',
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "SC_DQ_HTTPONLY_OTHER",
            'Set-Cookie: "FirstSecret", HttpOnly, other=SecondSecret',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_DQ_DISCARD_DQ",
            'Set-Cookie: "FirstSecret", Discard, "SecondSecret"',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_KV_HTTPONLY_OTHER",
            "Set-Cookie: a=1, HttpOnly, other=SecondSecret",
            "Set-Cookie: [REDACTED]",
            ("SecondSecret",),
            (),
            True,
        ),
        (
            "SC_KV_DQ_HTTPONLY_OTHER",
            'Set-Cookie: a=1, "SecondSecret", HttpOnly, other=ThirdSecret',
            "Set-Cookie: [REDACTED]",
            ("SecondSecret", "ThirdSecret"),
            (),
            True,
        ),
        (
            "SC_DQ_SEMI_EXTFLAG",
            'Set-Cookie: "FirstSecret"; CustomExtFlag; other=SecondSecret',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_DQ_SEMI_DISCARD",
            'Set-Cookie: "FirstSecret"; Discard',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "SC_DQ_COMMA_EXTFLAG_HTTPONLY",
            'Set-Cookie: "FirstSecret", CustomExtFlag, HttpOnly',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret",),
            (),
            True,
        ),
        (
            "MSG_DQ_WITH_SQ_BEFORE_COOKIE",
            (
                'msg="hello \'world" Cookie: sid=FirstSecret,'
                "'SecondCont'; other=ThirdSecret"
            ),
            'msg="hello \'world" Cookie: [REDACTED]',
            ("FirstSecret", "SecondCont", "ThirdSecret"),
            (),
            True,
        ),
    )
    for (
        case_name,
        text,
        expected_decoded,
        secrets,
        kept,
        inline_585k,
    ) in cookie_boundary_container_and_flag_cases:
      for mode in ("raw", "small_json", "585k_json", "post2048_json"):
        with self.subTest(cookie_boundary=case_name, mode=mode):
          if mode == "raw":
            out = scrub_sensitive_text(text)
            decoded = out
          elif mode == "small_json":
            payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
            out = scrub_sensitive_text(payload)
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["msg"]
          elif mode == "585k_json":
            if inline_585k:
              payload = json.dumps(
                  {"status": "CARD_EXPIRED", "msg": pad_585k + text}
              )
              out = scrub_sensitive_text(payload)
              parsed = json.loads(out)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              decoded = parsed["msg"][len(pad_585k) :]
            else:
              payload = json.dumps(
                  {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
              )
              out = scrub_sensitive_text(payload)
              parsed = json.loads(out)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              decoded = parsed["msg"]
          else:
            payload = json.dumps(
                {
                    "status": "CARD_EXPIRED",
                    "items": post2048_items,
                    "msg": text,
                }
            )
            out = scrub_sensitive_text(payload)
            parsed = json.loads(out)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["msg"]
          if expected_decoded is not None:
            self.assertEqual(decoded, expected_decoded)
          for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, decoded)
          for keep in kept:
            self.assertIn(keep, decoded)

    with self.subTest(cookie_boundary_scale="many_cookie_long_tail"):
      text = (
          "; ".join(f"Cookie: s{i}=Secret{i}" for i in range(4000))
          + " "
          + ("x" * 20000)
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret3999", out)

    with self.subTest(cookie_boundary_scale="set_cookie_alternating_flags"):
      text = 'Set-Cookie: "a", ' + ('HttpOnly, "b", ' * 4000) + "other=Secret"
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)
      self.assertNotIn('"a"', out)
      self.assertNotIn('"b"', out)

    cookie_diag_status_container_and_multihop_flag_cases = (
        (
            "STATUS_SEMI_EXPIRED",
            'Cookie: sid=abc; "expired"',
            'Cookie: [REDACTED]; "expired"',
            ("abc",),
            ('"expired"',),
            True,
        ),
        (
            "STATUS_SEMI_UNAUTHORIZED",
            'Cookie: sid=abc; "unauthorized"',
            'Cookie: [REDACTED]; "unauthorized"',
            ("abc",),
            ('"unauthorized"',),
            True,
        ),
        (
            "STATUS_SEMI_INVALID",
            'Cookie: sid=abc; "invalid"',
            'Cookie: [REDACTED]; "invalid"',
            ("abc",),
            ('"invalid"',),
            True,
        ),
        (
            "STATUS_SEMI_REVOKED",
            'Cookie: sid=abc; "revoked"',
            'Cookie: [REDACTED]; "revoked"',
            ("abc",),
            ('"revoked"',),
            True,
        ),
        (
            "STATUS_SEMI_FORBIDDEN",
            'Cookie: sid=abc; "forbidden"',
            'Cookie: [REDACTED]; "forbidden"',
            ("abc",),
            ('"forbidden"',),
            True,
        ),
        (
            "STATUS_SEMI_UNAUTHENTICATED",
            'Cookie: sid=abc; "unauthenticated"',
            'Cookie: [REDACTED]; "unauthenticated"',
            ("abc",),
            ('"unauthenticated"',),
            True,
        ),
        (
            "STATUS_SEMI_TIMEOUT",
            'Cookie: sid=abc; "timeout"',
            'Cookie: [REDACTED]; "timeout"',
            ("abc",),
            ('"timeout"',),
            True,
        ),
        (
            "STATUS_SEMI_FAILED",
            'Cookie: sid=abc; "failed"',
            'Cookie: [REDACTED]; "failed"',
            ("abc",),
            ('"failed"',),
            True,
        ),
        (
            "STATUS_SEMI_ERROR",
            'Cookie: sid=abc; "error"',
            'Cookie: [REDACTED]; "error"',
            ("abc",),
            ('"error"',),
            True,
        ),
        (
            "STATUS_SEMI_DENIED",
            'Cookie: sid=abc; "denied"',
            'Cookie: [REDACTED]; "denied"',
            ("abc",),
            ('"denied"',),
            True,
        ),
        (
            "STATUS_SEMI_ERR_EXPIRED",
            'Cookie: sid=abc; "error: expired"',
            'Cookie: [REDACTED]; "error: expired"',
            ("abc",),
            ('"error: expired"',),
            True,
        ),
        (
            "STATUS_COMMA_SQ_EXPIRED",
            "Cookie: sid=abc, 'expired'",
            "Cookie: [REDACTED], 'expired'",
            ("abc",),
            ("'expired'",),
            True,
        ),
        (
            "STATUS_COMMA_DQ_EXPIRED",
            'Cookie: sid=FirstCanary, "expired"',
            'Cookie: [REDACTED], "expired"',
            ("FirstCanary",),
            ('"expired"',),
            True,
        ),
        (
            "STATUS_BRACK_WRAP_DQ_EXPIRED",
            '[Cookie: sid=FirstCanary, "expired"]',
            '[Cookie: [REDACTED], "expired"]',
            ("FirstCanary",),
            ('"expired"',),
            True,
        ),
        (
            "STATUS_COMMA_LABEL_EXPIRED",
            'Cookie: sid=FirstCanary, "status: expired"',
            'Cookie: [REDACTED], "status: expired"',
            ("FirstCanary",),
            ('"status: expired"',),
            True,
        ),
        (
            "STATUS_SEMI_EXPIRED_OTHER",
            'Cookie: sid=abc; "expired"; other=SecondSecret',
            'Cookie: [REDACTED]; "expired"; [REDACTED]',
            ("abc", "SecondSecret"),
            ('"expired"',),
            True,
        ),
        (
            "DIAG_ARR_CARD",
            'Cookie: sid=FirstCanary; ["CARD_EXPIRED"]; other=SecondCanary',
            'Cookie: [REDACTED]; ["CARD_EXPIRED"]; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('["CARD_EXPIRED"]',),
            True,
        ),
        (
            "NEG_ARR_SECRET",
            'Cookie: sid=FirstCanary; ["SecretValue"]; other=SecondCanary',
            None,
            ("FirstCanary", "SecretValue", "SecondCanary"),
            (),
            False,
        ),
        (
            "NEG_ARR_MIXED",
            (
                'Cookie: sid=FirstCanary; ["CARD_EXPIRED", "SecretValue"];'
                " other=SecondCanary"
            ),
            None,
            ("FirstCanary", "SecretValue", "SecondCanary"),
            (),
            False,
        ),
        (
            "BARE_COMMA_ARR_EQ",
            'Cookie: sid=abc,["other=SecondSecret"]',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
            True,
        ),
        (
            "BARE_COMMA_JSON_OBJ",
            'Cookie: sid=abc,{"other":"SecondSecret"}',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
            True,
        ),
        (
            "BARE_COMMA_ARR_SECRET",
            'Cookie: sid=abc,["SecretValue"]',
            "Cookie: [REDACTED]",
            ("abc", "SecretValue"),
            (),
            True,
        ),
        (
            "BARE_COMMA_BS_ARR_SECRET",
            r'Cookie: sid=abc,\["SecretValue"]',
            "Cookie: [REDACTED]",
            ("abc", "SecretValue"),
            (),
            False,
        ),
        (
            "BARE_COMMA_BS_JSON_OBJ",
            r'Cookie: sid=abc,\{"other":"SecretValue"}',
            "Cookie: [REDACTED]",
            ("abc", "SecretValue"),
            (),
            False,
        ),
        (
            "BARE_COMMA_PAREN_SECRET",
            'Cookie: sid=abc,("SecretValue")',
            "Cookie: [REDACTED]",
            ("abc", "SecretValue"),
            (),
            True,
        ),
        (
            "EXPRESS_JSON_COOKIE",
            'Cookie: session=j:{"u":"FirstCanary"}; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "SIGNED_JSON_COOKIE",
            'Cookie: state={"u":"FirstCanary"}.HmacSig; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "OVER1K_JSON_OBJ_VALUE",
            (
                'Cookie: prefs={"a":"'
                + ("x" * 1200)
                + '","b":"Secret2"}, other=Secret3'
            ),
            "Cookie: [REDACTED]",
            ("Secret2", "Secret3"),
            (),
            True,
        ),
        (
            "OVER1K_JSON_ARR_VALUE",
            ('Cookie: items=["' + ("x" * 1200) + '","Secret2"], other=Secret3'),
            "Cookie: [REDACTED]",
            ("Secret2", "Secret3"),
            (),
            True,
        ),
        (
            "PAREN_TUPLE_VALUE",
            'Cookie: prefs=(a, "Secret1"), other=Secret2',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "SC_DQ_MULTIHOP_FLAGS_OTHER",
            'Set-Cookie: "FirstSecret", Custom1, Custom2, other=SecondSecret',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_DQ_SEMI_MULTIHOP_FLAGS_OTHER",
            'Set-Cookie: "FirstSecret"; Custom1, Custom2, other=SecondSecret',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_KV_SEMI_MULTIHOP_FLAGS_OTHER",
            "Set-Cookie: sid=FirstCanary; Custom1, Custom2, other=SecondCanary",
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "SC_LEAD_DQ_MULTIHOP_FLAGS_OTHER",
            (
                'Set-Cookie: sid=ZeroCanary; "FirstCanary",'
                " Custom1, Custom2, other=SecondCanary"
            ),
            "Set-Cookie: [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "SC_DQ_MULTIHOP_FLAGS_DQ",
            'Set-Cookie: "FirstSecret", Custom1, Custom2, "SecondSecret"',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "SC_KV_FLAG_OBJ_OTHER",
            (
                'Set-Cookie: sid=FirstCanary; Custom1, {"u":"SecondCanary"};'
                " other=ThirdCanary"
            ),
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            True,
        ),
        (
            "SC_DQ_EXT_HTTPONLY_OTHER",
            (
                'Set-Cookie: "FirstSecret", extflag1, extflag2;'
                " HttpOnly; other=SecondSecret"
            ),
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "COOKIE_SEMI_DQ_TRAILING_WORD",
            'Cookie: sid=FirstCanary; "SecondCanary"; trailing_word',
            "Cookie: [REDACTED]; trailing_word",
            ("FirstCanary", "SecondCanary"),
            ("trailing_word",),
            True,
        ),
        (
            "COOKIE_DQ_COMMA_OBJ_OTHER",
            (
                'Cookie: sid=ZeroCanary; "FirstCanary",'
                ' {"u":"SecondCanary"}; other=ThirdCanary'
            ),
            "Cookie: [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            True,
        ),
    )

    pad_585k = "p" * 585_000
    post2048_items = [{"k": "v"}] * 2100
    for (
        case_name,
        text,
        expected_decoded,
        secrets,
        kept,
        inline_585k,
    ) in cookie_diag_status_container_and_multihop_flag_cases:
      for mode in ("raw", "small_json", "585k_json", "post2048_json"):
        with self.subTest(cookie_diag_case=case_name, mode=mode):
          if mode == "raw":
            payload = text
          elif mode == "small_json":
            payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
          elif mode == "585k_json":
            if inline_585k:
              payload = json.dumps(
                  {"status": "CARD_EXPIRED", "msg": pad_585k + text}
              )
            else:
              payload = json.dumps(
                  {
                      "status": "CARD_EXPIRED",
                      "pad": pad_585k,
                      "msg": text,
                  }
              )
          else:
            payload = json.dumps(
                {
                    "status": "CARD_EXPIRED",
                    "items": post2048_items,
                    "msg": text,
                }
            )

          scrubbed = scrub_sensitive_text(payload)
          if mode == "raw":
            decoded = scrubbed
          else:
            parsed = json.loads(scrubbed)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            if mode == "585k_json" and inline_585k:
              decoded = parsed["msg"][len(pad_585k) :]
            else:
              decoded = parsed["msg"]

          if expected_decoded is not None:
            self.assertEqual(decoded, expected_decoded)
          for secret in secrets:
            self.assertNotIn(secret, scrubbed)
            self.assertNotIn(secret, decoded)
          for keep in kept:
            self.assertIn(keep, decoded)

    with self.subTest(cookie_multihop_scale="set_cookie_custom_flags_prose"):
      text = "Set-Cookie: sid=a; " + ("Custom1, " * 4000) + "prose"
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertIn("prose", out)

    with self.subTest(cookie_multihop_scale="set_cookie_custom_flags_secret"):
      text = "Set-Cookie: sid=a; " + ("Custom1, " * 4000) + "other=Secret"
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(cookie_multihop_scale="cookie_quoted_obj_chain"):
      text = "Cookie: sid=a; " + ('"x", {"u":"y"}, ' * 4000) + "other=Secret"
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(cookie_multihop_scale="unclosed_comma_dq_chain"):
      text = "Cookie: sid=a" + (",seg" * 4000) + ',"unclosed; other=Secret'
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(cookie_multihop_scale="large_json_cookie_val"):
      text = (
          'Cookie: prefs={"a":"'
          + ("x" * 2000)
          + '","b":"Secret"}, other=Secret2'
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)
      self.assertNotIn("Secret2", out)

    cookie_quote_delimiter_and_compact_unclosed_cases = (
        (
            "COMPACT_UNCLOSED_DQ_SEMI",
            'Cookie: sid=abc,"unclosed; other=SecondSecret',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "UNCLOSED_DQ_PROSE_SEMI",
            'Cookie: sid=FirstSecret,"unclosed prose; status=CARD_EXPIRED',
            'Cookie: [REDACTED],"unclosed prose; status=CARD_EXPIRED',
            ("FirstSecret",),
            ('"unclosed prose', "CARD_EXPIRED"),
        ),
        (
            "ADJACENT_DQ_WORD_SEMI",
            'Cookie: sid=FirstSecret,"hello"world; status=CARD_EXPIRED',
            'Cookie: [REDACTED],"hello"world; status=CARD_EXPIRED',
            ("FirstSecret",),
            ('"hello"world', "CARD_EXPIRED"),
        ),
        (
            "ADJACENT_SQ_WORD_SEMI",
            "Cookie: sid=FirstSecret,'hello'world; status=CARD_EXPIRED",
            "Cookie: [REDACTED],'hello'world; status=CARD_EXPIRED",
            ("FirstSecret",),
            ("'hello'world", "CARD_EXPIRED"),
        ),
        (
            "ADJACENT_DQ_SECRET_SUFFIX",
            'Cookie: sid=abc,"Secret"Suffix',
            'Cookie: [REDACTED],"Secret"Suffix',
            ("abc",),
            ('"Secret"Suffix',),
        ),
        (
            "MID_VALUE_BRACE_DIAG",
            'Cookie: sid=FirstSecret{"status":"CARD_EXPIRED"}',
            'Cookie: [REDACTED]{"status":"CARD_EXPIRED"}',
            ("FirstSecret",),
            (),
        ),
        (
            "MID_VALUE_PAREN_DETAIL",
            "Cookie: sid=FirstSecret(see detail; status=CARD_EXPIRED)",
            "Cookie: [REDACTED](see detail; status=CARD_EXPIRED)",
            ("FirstSecret",),
            (),
        ),
        (
            "MID_VALUE_BRACKET_SUFFIX",
            "Cookie: sid=abc[123]; other=SecondSecret",
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "MID_VALUE_UNCLOSED_BRACE",
            "Cookie: sid=abc{foo=Secret2; other=SecondSecret",
            None,
            ("abc", "Secret2", "SecondSecret"),
            (),
        ),
        (
            "OVER_1K_COOKIE_OBJ",
            (
                'Cookie: prefs={"a":"'
                + ("x" * 1200)
                + '","b":"Secret2"}, other=Secret3'
            ),
            "Cookie: [REDACTED]",
            ("Secret2", "Secret3"),
            (),
        ),
        (
            "OVER_1K_COOKIE_ARR",
            ('Cookie: items=["' + ("x" * 1200) + '","Secret2"], other=Secret3'),
            "Cookie: [REDACTED]",
            ("Secret2", "Secret3"),
            (),
        ),
        (
            "PAREN_COOKIE_VALUE",
            'Cookie: prefs=(a, "Secret1"), other=Secret2',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
        ),
        (
            "SHORT_PREFIX_DIAG_OBJ",
            'Cookie: err=e:{"error":"CARD_EXPIRED"}; other=SecondSecret',
            "Cookie: [REDACTED]",
            ("SecondSecret",),
            (),
        ),
    )

    cookie_quoted_cont_prose_and_container_chain_cases = (
        (
            "COMMA_DQ_PROSE_PLAIN",
            'Cookie: sid=FirstSecret, "see docs"; plain prose',
            'Cookie: [REDACTED], "see docs"; plain prose',
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_DQ_PROSE_EXPIRED",
            'Cookie: sid=FirstSecret, "see docs"; expired',
            'Cookie: [REDACTED], "see docs"; expired',
            ("FirstSecret",),
            (),
        ),
        (
            "SEMI_DQ_PROSE_EXPIRED",
            'Cookie: sid=FirstSecret; "see docs"; expired',
            'Cookie: [REDACTED]; "see docs"; expired',
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_SQ_PROSE_NOTE",
            "Cookie: sid=FirstSecret, 'see docs'; note without colon",
            "Cookie: [REDACTED], 'see docs'; note without colon",
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_DQ_PAREN_URL",
            (
                'Cookie: sid=FirstSecret, "see docs", (http://example);'
                " status=CARD_EXPIRED"
            ),
            (
                'Cookie: [REDACTED], "see docs", (http://example);'
                " status=CARD_EXPIRED"
            ),
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_DQ_PAREN_NOTE",
            'Cookie: sid=FirstSecret, "see docs", (see note); trailing',
            'Cookie: [REDACTED], "see docs", (see note); trailing',
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_DQ_INFO_COLON",
            'Cookie: sid=FirstSecret, "see docs"; INFO: done',
            'Cookie: [REDACTED], "see docs"; INFO: done',
            ("FirstSecret",),
            (),
        ),
        (
            "COMMA_PLAIN_PROSE_BRACK",
            "Cookie: sid=abc, [plain prose]",
            "Cookie: [REDACTED], [plain prose]",
            ("abc",),
            (),
        ),
        (
            "SEMI_PLAIN_PROSE_PAREN",
            "Cookie: sid=FirstSecret; (see note)",
            "Cookie: [REDACTED]; (see note)",
            ("FirstSecret",),
            (),
        ),
        (
            "SEMI_PLAIN_URL_PAREN",
            "Cookie: sid=FirstSecret; (http://example)",
            "Cookie: [REDACTED]; (http://example)",
            ("FirstSecret",),
            (),
        ),
        (
            "SEMI_PLAIN_PROSE_BRACK",
            "Cookie: sid=FirstSecret; [plain prose]",
            "Cookie: [REDACTED]; [plain prose]",
            ("FirstSecret",),
            (),
        ),
        (
            "SEMI_DQ_PROSE_TAIL",
            'Cookie: sid=ZeroCanary; "FirstCanary"; "Second" prose',
            'Cookie: [REDACTED]; "Second" prose',
            ("ZeroCanary", "FirstCanary"),
            (),
        ),
        (
            "DQ_COMMA_OBJ_EOL",
            'Cookie: sid=ZeroCanary; "FirstCanary", {"u":"SecondCanary"}',
            "Cookie: [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "SEMI_DQ_COMMA_BRACK_EOL",
            'Cookie: sid=FirstCanary; "SecondCanary", [ok]',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "COMMA_SP_OBJ_EOL",
            'Cookie: sid=abc, {"other":"Secret"}',
            "Cookie: [REDACTED]",
            ("abc", "Secret"),
            (),
        ),
        (
            "COMMA_SP_ARR_EOL",
            'Cookie: sid=abc, ["SecondSecret"]',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "LEAD_DQ_COMMA_OBJ_EOL",
            'Cookie: "FirstCanary", {"u":"SecondCanary"}',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "SC_DQ_CHAINED_BRACKS",
            'Set-Cookie: "a", [k1], [k2], other=Secret',
            "Set-Cookie: [REDACTED]",
            ("Secret", "k1", "k2"),
            (),
        ),
        (
            "COOKIE_LEAD_CHAINED_BRACKS",
            "Cookie: [k1], [k2], other=Secret",
            "Cookie: [REDACTED], [REDACTED], [REDACTED]",
            ("Secret", "k1", "k2"),
            (),
        ),
        (
            "COOKIE_KV_DQ_CHAINED_BRACKS",
            'Cookie: first=1, "a", [k1], [k2], other=Secret',
            "Cookie: [REDACTED]",
            ("Secret", "k1", "k2"),
            (),
        ),
        (
            "DIAG_ARR_EXPIRED",
            'Cookie: sid=FirstCanary; ["expired"]; other=SecondCanary',
            'Cookie: [REDACTED]; ["expired"]; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "DIAG_ARR_ERR_REVOKED",
            (
                'Cookie: sid=FirstCanary; ["error: expired", "revoked"];'
                " other=SecondCanary"
            ),
            (
                'Cookie: [REDACTED]; ["error: expired", "revoked"];'
                " [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
        ),
    )

    post2048_items_json = json.dumps(post2048_items)
    for case_group, cases in (
        (
            "quote_delimiter_and_compact_unclosed",
            cookie_quote_delimiter_and_compact_unclosed_cases,
        ),
        (
            "quoted_cont_prose_and_container_chain",
            cookie_quoted_cont_prose_and_container_chain_cases,
        ),
    ):
      for case_name, text, expected_decoded, secrets, kept in cases:
        for mode in ("raw", "small_json", "585k_json", "post2048_json"):
          with self.subTest(cookie_group=case_group, case=case_name, mode=mode):
            if mode == "raw":
              payload = text
            elif mode == "small_json":
              payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
            elif mode == "585k_json":
              payload = json.dumps(
                  {
                      "pad": pad_585k,
                      "status": "CARD_EXPIRED",
                      "msg": text,
                  }
              )
            elif isinstance(post2048_items, dict):
              payload = json.dumps(
                  {
                      **post2048_items,
                      "status": "CARD_EXPIRED",
                      "msg": text,
                  }
              )
            else:
              payload = json.dumps(
                  {
                      "items": post2048_items,
                      "status": "CARD_EXPIRED",
                      "msg": text,
                  }
              )

            scrubbed = scrub_sensitive_text(payload)
            if mode == "raw":
              decoded = scrubbed
            else:
              parsed = json.loads(scrubbed)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              decoded = parsed["msg"]

            if expected_decoded is not None:
              self.assertEqual(decoded, expected_decoded)
            for secret in secrets:
              if (
                  mode in ("raw", "small_json")
                  or (mode == "585k_json" and secret not in pad_585k)
                  or (
                      mode == "post2048_json"
                      and secret not in post2048_items_json
                  )
              ):
                self.assertNotIn(secret, scrubbed)
              self.assertNotIn(secret, decoded)
            for keep in kept:
              self.assertIn(keep, decoded)

    raw_malformed_json_cookie_cases = (
        (
            "MALFORMED_JSON_UNCLOSED_DQ_PROSE",
            (
                '{"msg": "Cookie: sid=FirstSecret,\\"unclosed prose;'
                ' status=CARD_EXPIRED", "bad": '
            ),
            ("FirstSecret",),
            ('\\"unclosed prose',),
        ),
        (
            "MALFORMED_JSON_ADJACENT_DQ_WORD",
            (
                '{"msg": "Cookie: sid=FirstSecret,\\"hello\\"world;'
                ' status=CARD_EXPIRED", "bad": '
            ),
            ("FirstSecret",),
            ('\\"hello\\"world',),
        ),
        (
            "JSON_CROSS_FIELD_SQ_VALID",
            (
                '{"msg": "Cookie: sid=FirstSecret,\'see",'
                ' "k": "x\', other=Secret2"}'
            ),
            ("FirstSecret",),
            ("'see", "Secret2"),
        ),
        (
            "JSON_CROSS_FIELD_SQ_TRUNCATED",
            (
                '{"msg": "Cookie: sid=FirstSecret,\'see",'
                ' "k": "x\', other=Secret2", "bad": '
            ),
            ("FirstSecret",),
            ("Secret2",),
        ),
        (
            "MALFORMED_JSON_UNCLOSED_SQ_SEMI",
            (
                '{"msg": "Cookie: sid=FirstSecret,\'unclosed;'
                ' other=Secret2", "bad": '
            ),
            ("FirstSecret", "Secret2"),
            (),
        ),
    )
    for (
        case_name,
        raw_payload,
        secrets,
        kept,
    ) in raw_malformed_json_cookie_cases:
      with self.subTest(malformed_json_cookie_case=case_name):
        scrubbed = scrub_sensitive_text(raw_payload)
        for secret in secrets:
          self.assertNotIn(secret, scrubbed)
        for keep in kept:
          self.assertIn(keep, scrubbed)

    with self.subTest(cookie_multihop_scale="cookie_4k_container_chain"):
      text = (
          "Cookie: "
          + ", ".join(f"[k{i}]" for i in range(4000))
          + ", other=Secret"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(
        cookie_multihop_scale="set_cookie_quoted_4k_container_chain"
    ):
      text = (
          'Set-Cookie: "a", '
          + ", ".join(f"[k{i}]" for i in range(4000))
          + ", other=Secret"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(
        cookie_multihop_scale="cookie_kv_quoted_4k_container_chain"
    ):
      text = (
          'Cookie: first=1, "a", '
          + ", ".join(f"[k{i}]" for i in range(4000))
          + ", other=Secret"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertNotIn("Secret", out)

    with self.subTest(cookie_multihop_scale="cookie_4k_prose_parens_chain"):
      text = "Cookie: sid=a" + "".join(f"; (note {i})" for i in range(4000))
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertIn("note 3999", out)
      self.assertNotIn("sid=a", out)

    with self.subTest(cookie_multihop_scale="cookie_4k_container_prose_abort"):
      text = (
          "Cookie: sid=a, "
          + ", ".join(f"[k{i}]" for i in range(4000))
          + ", plain prose"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
      self.assertLess(elapsed, 2.5)
      self.assertIn("plain prose", out)
      self.assertIn("k3999", out)

  def test_scrubber_cookie_iterative_chains_status_urls_and_stoppers(self):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    scale_cases = (
        (
            "set_cookie_obj_flag_250",
            "Set-Cookie: sid=a; "
            + ('{"u":1}, Custom1, ' * 250)
            + "other=Secret",
            None,
            ("Secret",),
        ),
        (
            "set_cookie_quoted_flag_250",
            'Set-Cookie: "FirstSecret", '
            + ('Custom1, {"u":1}, ' * 250)
            + "other=Secret",
            None,
            ("FirstSecret", "Secret"),
        ),
        (
            "set_cookie_obj_flag_4000",
            "Set-Cookie: sid=a; "
            + ('{"u":1}, Custom1, ' * 4000)
            + "other=Secret",
            2.5,
            ("Secret",),
        ),
        (
            "set_cookie_quoted_flag_4000",
            'Set-Cookie: "FirstSecret", '
            + ('Custom1, {"u":1}, ' * 4000)
            + "other=Secret",
            2.5,
            ("FirstSecret", "Secret"),
        ),
        (
            "set_cookie_mixed_quoted_flag_obj_4000",
            "Set-Cookie: sid=a; "
            + ('"x", Custom1, {"u":1}, ' * 4000)
            + "other=Secret",
            2.5,
            ("Secret",),
        ),
    )
    for name, text, max_sec, forbidden in scale_cases:
      with self.subTest(cookie_iterative_scale=name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, text)
        if max_sec is not None:
          self.assertLess(elapsed, max_sec)
        for token in forbidden:
          self.assertNotIn(token, out)

    def _assert_raw_and_json_cases(group_key, cases):
      for name, payload, expected, forbidden, required in cases:
        with self.subTest(**{group_key: name, "mode": "raw"}):
          out = scrub_sensitive_text(payload)
          if expected is not None:
            self.assertEqual(out, expected)
          for token in forbidden:
            self.assertNotIn(token, out)
          for token in required:
            self.assertIn(token, out)
        with self.subTest(**{group_key: name, "mode": "json"}):
          wrapped = json.dumps({"status": "CARD_EXPIRED", "msg": payload})
          scrubbed = scrub_sensitive_text(wrapped)
          parsed = json.loads(scrubbed)
          self.assertEqual(parsed["status"], "CARD_EXPIRED")
          msg = parsed["msg"]
          if expected is not None:
            self.assertEqual(msg, expected)
          for token in forbidden:
            self.assertNotIn(token, msg)
          for token in required:
            self.assertIn(token, msg)

    eol_and_container_cases = (
        (
            "cookie_quoted_two_obj",
            (
                'Cookie: sid=ZeroCanary; "FirstCanary", '
                '{"u":"SecondCanary"}, {"v":"ThirdCanary"}'
            ),
            "Cookie: [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
        ),
        (
            "cookie_kv_quoted_two_obj",
            'Cookie: sid=First, "a", {"b": "Secret1"}, {"c": "Secret2"}',
            "Cookie: [REDACTED]",
            ("First", "Secret1", "Secret2"),
            (),
        ),
        (
            "cookie_sid_two_obj",
            'Cookie: sid=a, {"u": "FirstCanary"}, {"v": "SecondCanary"}',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "cookie_lead_quoted_two_obj",
            'Cookie: "a", {"u": "FirstCanary"}, {"v": "SecondCanary"}',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "set_cookie_flag_obj",
            'Set-Cookie: sid=First; Custom1, {"u": "SecondSecret"}',
            "Set-Cookie: [REDACTED]",
            ("First", "SecondSecret"),
            (),
        ),
        (
            "set_cookie_flag_quoted_two_obj",
            (
                'Set-Cookie: sid=a; Custom1, "FirstCanary", '
                '{"u": "SecondCanary"}, {"v": "ThirdCanary"}'
            ),
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
        ),
        (
            "ctrl_lead_plain_brack",
            "Cookie: [plain prose]",
            "Cookie: [REDACTED]",
            (),
            (),
        ),
        (
            "ctrl_quoted_plain_brack",
            'Cookie: "see docs", [plain prose]',
            'Cookie: "[REDACTED]", [plain prose]',
            (),
            (", [plain prose]",),
        ),
        (
            "ctrl_semi_plain_brack",
            "Cookie: sid=FirstSecret; [plain prose]",
            "Cookie: [REDACTED]; [plain prose]",
            ("FirstSecret",),
            ("[plain prose]",),
        ),
        (
            "ctrl_comma_plain_brack",
            "Cookie: sid=abc, [plain prose]",
            "Cookie: [REDACTED], [plain prose]",
            ("abc",),
            ("[plain prose]",),
        ),
    )
    _assert_raw_and_json_cases("cookie_eol_chain", eol_and_container_cases)

    url_status_and_ok_cases = (
        (
            "brack_http_url",
            (
                'Cookie: sid=FirstSecret, "see docs", '
                "[http://example]; status=CARD_EXPIRED"
            ),
            (
                'Cookie: [REDACTED], "see docs", '
                "[http://example]; status=CARD_EXPIRED"
            ),
            ("FirstSecret",),
            ("[http://example]", "CARD_EXPIRED"),
        ),
        (
            "brack_see_http_url",
            "Cookie: sid=FirstSecret, [see http://example]",
            "Cookie: [REDACTED], [see http://example]",
            ("FirstSecret",),
            ("[see http://example]",),
        ),
        (
            "paren_http_url",
            (
                'Cookie: sid=FirstSecret, "see docs", '
                "(http://example); status=CARD_EXPIRED"
            ),
            (
                'Cookie: [REDACTED], "see docs", '
                "(http://example); status=CARD_EXPIRED"
            ),
            ("FirstSecret",),
            ("(http://example)", "CARD_EXPIRED"),
        ),
        (
            "paren_expired",
            "Cookie: sid=FirstCanary; (expired); other=SecondCanary",
            "Cookie: [REDACTED]; (expired); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("(expired)",),
        ),
        (
            "brack_expired",
            "Cookie: sid=FirstCanary; [expired]; other=SecondCanary",
            "Cookie: [REDACTED]; [expired]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[expired]",),
        ),
        (
            "paren_dq_expired",
            'Cookie: sid=FirstCanary; ("expired"); other=SecondCanary',
            'Cookie: [REDACTED]; ("expired"); [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('("expired")',),
        ),
        (
            "paren_sq_expired",
            "Cookie: sid=FirstCanary; ['expired']; other=SecondCanary",
            "Cookie: [REDACTED]; ['expired']; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("['expired']",),
        ),
        (
            "json_err_expired",
            (
                'Cookie: sid=FirstCanary; {"error": "expired"}; '
                "other=SecondCanary"
            ),
            'Cookie: [REDACTED]; {"error": "expired"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('{"error": "expired"}',),
        ),
        (
            "json_arr_expired",
            'Cookie: sid=FirstCanary; ["expired"]; other=SecondCanary',
            'Cookie: [REDACTED]; ["expired"]; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('["expired"]',),
        ),
        (
            "json_arr_err_revoked",
            (
                'Cookie: sid=FirstCanary; ["error: expired", "revoked"]; '
                "other=SecondCanary"
            ),
            (
                'Cookie: [REDACTED]; ["error: expired", "revoked"]; '
                "[REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            ('["error: expired", "revoked"]',),
        ),
        (
            "json_mixed_err_tok",
            (
                'Cookie: sid=FirstCanary; {"error": "expired", '
                '"token": "SecretVal"}; other=SecondCanary'
            ),
            None,
            ("FirstCanary", "SecretVal", "SecondCanary"),
            ('"expired"',),
        ),
        (
            "ctrl_json_arr_ok",
            'Cookie: sid=FirstCanary; ["ok"]; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "ctrl_dq_comma_ok",
            'Cookie: sid=FirstCanary; "SecondCanary", [ok]',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "ctrl_json_status_ok",
            (
                'Cookie: sid=FirstCanary; {"status": "ok"}; '
                "other=SecondCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            (),
        ),
    )
    _assert_raw_and_json_cases("cookie_url_status", url_status_and_ok_cases)

    interspan_diag_cases = (
        (
            "brack_pw_leak",
            (
                "Cookie: sid=FirstCanary"
                "[see detail password is SuperSecretCanary123]; "
                "next=SecondCanary"
            ),
            None,
            ("FirstCanary", "SuperSecretCanary123", "SecondCanary"),
            (),
        ),
        (
            "sc_brack_apikey_leak",
            (
                "Set-Cookie: sid=FirstCanary"
                "[see detail api_key is SuperSecretCanary123]; HttpOnly"
            ),
            None,
            ("FirstCanary", "SuperSecretCanary123"),
            (),
        ),
        (
            "brack_token_leak",
            (
                "Cookie: sid=FirstCanary"
                "[hello token is SuperSecretCanary123]; next=SecondCanary"
            ),
            None,
            ("FirstCanary", "SuperSecretCanary123", "SecondCanary"),
            (),
        ),
        (
            "ctrl_brack_card_exp",
            (
                "Cookie: sid=FirstCanary[CARD_EXPIRED happened]; "
                "next=SecondCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[CARD_EXPIRED happened]",),
        ),
        (
            "comma_paren_detail_diag",
            "Cookie: sid=FirstSecret,(see detail; status=CARD_EXPIRED)",
            "Cookie: [REDACTED],(see detail; status=CARD_EXPIRED)",
            ("FirstSecret",),
            ("status=CARD_EXPIRED",),
        ),
        (
            "comma_brace_detail_diag",
            "Cookie: sid=FirstSecret,{see detail; status=CARD_EXPIRED}",
            "Cookie: [REDACTED],{see detail; status=CARD_EXPIRED}",
            ("FirstSecret",),
            ("status=CARD_EXPIRED",),
        ),
    )
    _assert_raw_and_json_cases("cookie_interspan", interspan_diag_cases)

    stopper_and_status_cases = (
        (
            "sq_with_dq_stopper",
            "Cookie: sid=FirstSecret,'unclosed\"tok; other=Secret2",
            None,
            ("FirstSecret",),
            ("'unclosed\"tok; other=Secret2",),
        ),
        (
            "dq_with_brack_stopper",
            '[Cookie: sid=FirstSecret,"unclosed]ok; other=Secret2]',
            '[Cookie: [REDACTED],"unclosed]ok; other=Secret2]',
            ("FirstSecret",),
            ('"unclosed]ok; other=Secret2',),
        ),
        (
            "dq_with_brace_stopper",
            'Cookie: sid=FirstSecret,"unclosed}tok; other=Secret2',
            'Cookie: [REDACTED],"unclosed}tok; other=Secret2',
            ("FirstSecret",),
            ('"unclosed}tok; other=Secret2',),
        ),
        (
            "dq_nospace_status_card",
            (
                'Cookie: sid=FirstSecret,"unclosed_nospace; '
                "status=CARD_EXPIRED"
            ),
            ('Cookie: [REDACTED],"unclosed_nospace; ' "status=CARD_EXPIRED"),
            ("FirstSecret",),
            ('"unclosed_nospace', "status=CARD_EXPIRED"),
        ),
        (
            "sq_nospace_status_card",
            (
                "Cookie: sid=FirstSecret,'unclosed_nospace; "
                "status=CARD_EXPIRED"
            ),
            ("Cookie: [REDACTED],'unclosed_nospace; " "status=CARD_EXPIRED"),
            ("FirstSecret",),
            ("'unclosed_nospace", "status=CARD_EXPIRED"),
        ),
        (
            "compact_unclosed_pos",
            'Cookie: sid=abc,"unclosed; other=SecondSecret',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
        ),
        (
            "semi_dq_expired",
            'Cookie: sid=FirstCanary; "SecondCanary"; expired',
            "Cookie: [REDACTED]; expired",
            ("FirstCanary", "SecondCanary"),
            ("; expired",),
        ),
        (
            "semi_dq_revoked",
            'Cookie: sid=FirstCanary; "SecondCanary"; revoked',
            "Cookie: [REDACTED]; revoked",
            ("FirstCanary", "SecondCanary"),
            ("; revoked",),
        ),
        (
            "semi_dq_expired_other",
            (
                'Cookie: sid=ZeroCanary; "FirstCanary"; expired; '
                "other=SecondCanary"
            ),
            "Cookie: [REDACTED]; expired; [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary"),
            ("; expired;",),
        ),
        (
            "semi_dq_comma_dq_trail",
            (
                'Cookie: sid=FirstCanary; "SecondCanary", "ThirdCanary"; '
                "trailing_word"
            ),
            "Cookie: [REDACTED]; trailing_word",
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("trailing_word",),
        ),
        (
            "ctrl_semi_see_docs_expired",
            'Cookie: sid=FirstSecret; "see docs"; expired',
            'Cookie: [REDACTED]; "see docs"; expired',
            ("FirstSecret",),
            ('"see docs"; expired',),
        ),
        (
            "ctrl_comma_see_docs_expired",
            'Cookie: sid=FirstSecret, "see docs"; expired',
            'Cookie: [REDACTED], "see docs"; expired',
            ("FirstSecret",),
            ('"see docs"; expired',),
        ),
    )
    _assert_raw_and_json_cases("cookie_stopper", stopper_and_status_cases)

    with self.subTest(cookie_stopper_raw="raw_json_escaped_dq_stopper"):
      malformed = (
          '{"msg": "Cookie: sid=FirstSecret,\'unclosed\\"tok; '
          'other=Secret2", "bad": '
      )
      out = scrub_sensitive_text(malformed)
      self.assertNotIn("FirstSecret", out)
      self.assertIn("Secret2", out)

  def test_scrubber_cookie_markov_prose_nested_diag_and_unclosed_guards(self):
    from analytics.trajectory_extractor import _consume_cookie_header_value  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_585k = "p" * 585_000
    post2048_items = [{"k": "v"}] * 2100
    modes = ("raw", "small_json", "585k_json", "post2048_json")

    def _assert_four_mode_cases(cases):
      for name, text, expected, forbidden, required, inline_585k in cases:
        for mode in modes:
          with self.subTest(case=name, mode=mode):
            if mode == "raw":
              payload = text
              scrubbed = scrub_sensitive_text(payload)
              decoded = scrubbed
            elif mode == "small_json":
              payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
              scrubbed = scrub_sensitive_text(payload)
              parsed = json.loads(scrubbed)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              decoded = parsed["msg"]
            elif mode == "585k_json":
              if inline_585k:
                payload = json.dumps(
                    {"status": "CARD_EXPIRED", "msg": pad_585k + text}
                )
              else:
                payload = json.dumps(
                    {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
                )
              scrubbed = scrub_sensitive_text(payload)
              parsed = json.loads(scrubbed)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              if inline_585k:
                self.assertTrue(parsed["msg"].startswith(pad_585k))
                decoded = parsed["msg"][len(pad_585k) :]
              else:
                self.assertEqual(parsed["pad"], pad_585k)
                decoded = parsed["msg"]
            else:
              payload = json.dumps(
                  {
                      "status": "CARD_EXPIRED",
                      "items": post2048_items,
                      "msg": text,
                  }
              )
              scrubbed = scrub_sensitive_text(payload)
              parsed = json.loads(scrubbed)
              self.assertEqual(parsed["status"], "CARD_EXPIRED")
              decoded = parsed["msg"]

            if expected is not None:
              self.assertEqual(decoded, expected)
            for tok in forbidden:
              self.assertNotIn(tok, scrubbed)
              self.assertNotIn(tok, decoded)
            for tok in required:
              self.assertIn(tok, decoded)

    quoted_chain_and_ext_flag_cases = (
        (
            "markov_dq_prose",
            'Cookie: x=0; k=v,[c1]; "SecretA", "SecretB"; prose',
            "Cookie: [REDACTED]; prose",
            ("SecretA", "SecretB"),
            ("; prose",),
            True,
        ),
        (
            "markov_sq_prose",
            "Cookie: x=0; k=v,[c1]; 'SecretA', 'SecretB'; prose",
            "Cookie: [REDACTED]; prose",
            ("SecretA", "SecretB"),
            ("; prose",),
            True,
        ),
        (
            "markov_spaced_q_note_b",
            'Cookie: sid=FirstSecret; "q 0"; [note], "b"; prose',
            'Cookie: [REDACTED]; "q 0"; [note], "b"; prose',
            ("FirstSecret",),
            ('"q 0"; [note], "b"; prose',),
            True,
        ),
        (
            "markov_see_docs_hello",
            'Cookie: sid=FirstSecret; "see docs", "hello"; trailing_word',
            'Cookie: [REDACTED]; "see docs", "hello"; trailing_word',
            ("FirstSecret",),
            ('"see docs", "hello"; trailing_word',),
            True,
        ),
        (
            "markov_comma_see_docs",
            'Cookie: sid=FirstSecret, "see docs"',
            'Cookie: [REDACTED], "see docs"',
            ("FirstSecret",),
            ('"see docs"',),
            True,
        ),
        (
            "markov_semi_see_docs",
            'Cookie: sid=FirstSecret; "see docs"',
            'Cookie: [REDACTED]; "see docs"',
            ("FirstSecret",),
            ('"see docs"',),
            True,
        ),
        (
            "markov_comma_see_docs_card",
            'Cookie: sid=FirstSecret, "see docs"; CARD_EXPIRED',
            'Cookie: [REDACTED], "see docs"; CARD_EXPIRED',
            ("FirstSecret",),
            ('"see docs"; CARD_EXPIRED',),
            True,
        ),
        (
            "markov_comma_see_docs_arr_exp",
            'Cookie: sid=FirstSecret, "see docs"; ["expired"]',
            'Cookie: [REDACTED], "see docs"; ["expired"]',
            ("FirstSecret",),
            ('"see docs"; ["expired"]',),
            True,
        ),
        (
            "markov_comma_see_docs_obj_exp",
            'Cookie: sid=FirstSecret, "see docs"; {"error": "expired"}',
            'Cookie: [REDACTED], "see docs"; {"error": "expired"}',
            ("FirstSecret",),
            ('"see docs"; {"error": "expired"}',),
            True,
        ),
        (
            "markov_semi_see_docs_obj_exp",
            'Cookie: sid=FirstSecret; "see docs"; {"error": "expired"}',
            'Cookie: [REDACTED]; "see docs"; {"error": "expired"}',
            ("FirstSecret",),
            ('"see docs"; {"error": "expired"}',),
            True,
        ),
        (
            "tok_expired_other",
            'Cookie: sid=FirstCanary, "tok"; expired; other=SecondCanary',
            "Cookie: [REDACTED]; expired; [REDACTED]",
            ("FirstCanary", "tok", "SecondCanary"),
            ("; expired;",),
            True,
        ),
        (
            "expired_comma_other",
            "Cookie: sid=FirstCanary; expired, other=SecondCanary",
            "Cookie: [REDACTED]; expired, [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("; expired,",),
            True,
        ),
        (
            "set_cookie_ext_flag_trail",
            "Set-Cookie: sid=FirstSecret; CustomFlag; trailing",
            "Set-Cookie: [REDACTED]; trailing",
            ("FirstSecret",),
            ("; trailing",),
            True,
        ),
        (
            "set_cookie_see_docs_ext_flag_trail",
            'Set-Cookie: sid=FirstSecret; "see docs"; CustomFlag; trailing',
            'Set-Cookie: [REDACTED]; "see docs"; CustomFlag; trailing',
            ("FirstSecret",),
            ('"see docs"; CustomFlag; trailing',),
            True,
        ),
        (
            "ctrl_quoted_two_obj",
            'Cookie: sid=ZeroCanary; "FirstCanary", {"u":"SecondCanary"}, {"v":"ThirdCanary"}',
            "Cookie: [REDACTED]",
            ("ZeroCanary", "FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            True,
        ),
        (
            "ctrl_dq_comma_ok",
            'Cookie: sid=FirstCanary; "SecondCanary", [ok]',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "ctrl_semi_dq_expired",
            'Cookie: sid=FirstCanary; "SecondCanary"; expired',
            "Cookie: [REDACTED]; expired",
            ("FirstCanary", "SecondCanary"),
            ("; expired",),
            True,
        ),
        (
            "ctrl_semi_dq_revoked",
            'Cookie: sid=FirstCanary; "SecondCanary"; revoked',
            "Cookie: [REDACTED]; revoked",
            ("FirstCanary", "SecondCanary"),
            ("; revoked",),
            True,
        ),
        (
            "ctrl_semi_dq_comma_dq_trail",
            'Cookie: sid=FirstCanary; "SecondCanary", "ThirdCanary"; trailing_word',
            "Cookie: [REDACTED]; trailing_word",
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("; trailing_word",),
            True,
        ),
    )
    _assert_four_mode_cases(quoted_chain_and_ext_flag_cases)

    prose_and_diag_container_cases = (
        (
            "spaced_brack_card_other",
            "Cookie: sid=FirstSecret, [see CARD_EXPIRED details]; other=SecondSecret",
            "Cookie: [REDACTED], [see CARD_EXPIRED details]; [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            ("[see CARD_EXPIRED details]",),
            True,
        ),
        (
            "spaced_brack_url_card",
            "Cookie: sid=FirstSecret, [see http://example]; status=CARD_EXPIRED",
            "Cookie: [REDACTED], [see http://example]; status=CARD_EXPIRED",
            ("FirstSecret",),
            ("[see http://example]; status=CARD_EXPIRED",),
            True,
        ),
        (
            "spaced_paren_url_card",
            "Cookie: sid=FirstSecret, (http://example); status=CARD_EXPIRED",
            "Cookie: [REDACTED], (http://example); status=CARD_EXPIRED",
            ("FirstSecret",),
            ("(http://example); status=CARD_EXPIRED",),
            True,
        ),
        (
            "compact_brack_url",
            "Cookie: sid=FirstSecret,[see http://example]",
            "Cookie: [REDACTED],[see http://example]",
            ("FirstSecret",),
            (",[see http://example]",),
            True,
        ),
        (
            "compact_brack_url_card",
            "Cookie: sid=FirstSecret,[see http://example]; status=CARD_EXPIRED",
            "Cookie: [REDACTED],[see http://example]; status=CARD_EXPIRED",
            ("FirstSecret",),
            (",[see http://example]; status=CARD_EXPIRED",),
            True,
        ),
        (
            "compact_brack_card_other",
            "Cookie: sid=FirstSecret,[see CARD_EXPIRED details]; other=Secret2",
            "Cookie: [REDACTED],[see CARD_EXPIRED details]; [REDACTED]",
            ("FirstSecret", "Secret2"),
            (",[see CARD_EXPIRED details];",),
            True,
        ),
        (
            "brack_label_note",
            "Cookie: sid=FirstSecret, [note: see docs]",
            "Cookie: [REDACTED], [note: see docs]",
            ("FirstSecret",),
            ("[note: see docs]",),
            True,
        ),
        (
            "interspan_brack_label_exp",
            "Cookie: sid=FirstCanary[error: card expired]; next=SecondCanary",
            "Cookie: [REDACTED][error: card expired]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[error: card expired];",),
            True,
        ),
        (
            "safe_dict_prose_note",
            'Cookie: sid=FirstSecret, {"msg": "plain prose note"}',
            'Cookie: [REDACTED], {"msg": "plain prose note"}',
            ("FirstSecret",),
            ('{"msg": "plain prose note"}',),
            True,
        ),
        (
            "list_prose_notes",
            'Cookie: sid=FirstSecret, ["see docs", "plain note"]',
            'Cookie: [REDACTED], ["see docs", "plain note"]',
            ("FirstSecret",),
            ('["see docs", "plain note"]',),
            True,
        ),
        (
            "compact_brace_detail_exp",
            "Cookie: sid=FirstSecret,{see detail; status=expired}",
            "Cookie: [REDACTED],{see detail; status=expired}",
            ("FirstSecret",),
            (",{see detail; status=expired}",),
            True,
        ),
        (
            "compact_brack_detail_exp",
            "Cookie: sid=FirstSecret,[see detail; status=expired]",
            "Cookie: [REDACTED],[see detail; status=expired]",
            ("FirstSecret",),
            (",[see detail; status=expired]",),
            True,
        ),
        (
            "compact_brace_leak_card",
            "Cookie: sid=FirstSecret,{see detail secret=LeakMe; status=CARD_EXPIRED}",
            "Cookie: [REDACTED],{see detail secret=[REDACTED]; status=CARD_EXPIRED}",
            ("FirstSecret", "LeakMe"),
            (",{see detail secret=[REDACTED]; status=CARD_EXPIRED}",),
            True,
        ),
        (
            "compact_paren_leak_card",
            "Cookie: sid=FirstSecret,(see detail token=LeakMe; status=CARD_EXPIRED)",
            "Cookie: [REDACTED],(see detail token=[REDACTED]; status=CARD_EXPIRED)",
            ("FirstSecret", "LeakMe"),
            (",(see detail token=[REDACTED]; status=CARD_EXPIRED)",),
            True,
        ),
        (
            "mixed_card_pw_brack",
            "Cookie: sid=FirstSecret, [see CARD_EXPIRED password is SecretVal]; other=SecondSecret",
            "Cookie: [REDACTED], [see CARD_EXPIRED password is [REDACTED]]; [REDACTED]",
            ("FirstSecret", "SecretVal", "SecondSecret"),
            (
                "CARD_EXPIRED",
                "[see CARD_EXPIRED password is [REDACTED]]; [REDACTED]",
            ),
            True,
        ),
        (
            "ctrl_brack_pw_other",
            "Cookie: sid=FirstSecret, [see password is Secret]; other=SecondSecret",
            None,
            ("FirstSecret", "Secret", "SecondSecret"),
            (),
            True,
        ),
        (
            "ctrl_dict_unsafe_key",
            'Cookie: sid=FirstSecret, {"other": "Secret"}',
            None,
            ("FirstSecret", "Secret"),
            (),
            True,
        ),
        (
            "ctrl_list_single_tok",
            'Cookie: sid=FirstSecret, ["SecondSecret"]',
            None,
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "ctrl_dict_single_tok",
            'Cookie: sid=FirstSecret, {"msg": "SingleTokenSecret"}',
            None,
            ("FirstSecret", "SingleTokenSecret"),
            (),
            True,
        ),
    )
    _assert_four_mode_cases(prose_and_diag_container_cases)

    nested_failure_json_cases = (
        (
            "nested_exp",
            'Cookie: sid=FirstCanary; {"error": {"reason": "expired"}}; other=SecondCanary',
            'Cookie: [REDACTED]; {"error": {"reason": "expired"}}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('{"error": {"reason": "expired"}}',),
            True,
        ),
        (
            "nested_exp_token",
            'Cookie: sid=FirstCanary; {"error": {"reason": "expired", "token": "Secret123"}}; other=SecondCanary',
            None,
            ("FirstCanary", "Secret123", "SecondCanary"),
            ('"reason"', '"expired"', '"[REDACTED]"'),
            True,
        ),
        (
            "comma_card_declined",
            'Cookie: sid=FirstSecret, {"error": "card declined"}',
            'Cookie: [REDACTED], {"error": "card declined"}',
            ("FirstSecret",),
            ('{"error": "card declined"}',),
            True,
        ),
        (
            "semi_card_declined",
            'Cookie: sid=FirstCanary; {"error": "card declined"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"error": "card declined"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('{"error": "card declined"}',),
            True,
        ),
    )
    _assert_four_mode_cases(nested_failure_json_cases)

    unclosed_and_escape_cases = (
        (
            "raw_esc_tab",
            r'Cookie: sid=FirstSecret,"unclosed\ttok; other=Secret2',
            r'Cookie: [REDACTED],"unclosed\ttok; other=Secret2',
            ("FirstSecret",),
            (r'"unclosed\ttok; other=Secret2',),
            False,
        ),
        (
            "raw_esc_nl",
            r'Cookie: sid=FirstSecret,"unclosed\ntok; other=Secret2',
            r'Cookie: [REDACTED],"unclosed\ntok; other=Secret2',
            ("FirstSecret",),
            (r'"unclosed\ntok; other=Secret2',),
            False,
        ),
        (
            "empty_dq_semi_line",
            'x = "line1\nCookie: a=1,"; count=1',
            'x = "line1\nCookie: [REDACTED],"; count=1',
            (),
            (',"; count=1',),
            True,
        ),
        (
            "empty_dq_two_cookies",
            'x = "Cookie: a=1," + bar; Cookie: b=2,"; count=1',
            'x = "Cookie: [REDACTED]," + bar; Cookie: [REDACTED],"; count=1',
            (),
            ('+ bar; Cookie: [REDACTED],"; count=1',),
            True,
        ),
        (
            "ctrl_compact_unclosed",
            'Cookie: sid=abc,"unclosed; other=SecondSecret',
            "Cookie: [REDACTED]",
            ("abc", "SecondSecret"),
            (),
            True,
        ),
        (
            "ctrl_compact_card",
            'Cookie: sid=FirstSecret,"unclosed_nospace; status=CARD_EXPIRED',
            'Cookie: [REDACTED],"unclosed_nospace; status=CARD_EXPIRED',
            ("FirstSecret",),
            ('"unclosed_nospace; status=CARD_EXPIRED',),
            True,
        ),
    )
    _assert_four_mode_cases(unclosed_and_escape_cases)

    with self.subTest(direct="empty_dq_boundary"):
      self.assertEqual(
          _consume_cookie_header_value(
              'x = "Cookie: a=1,"; count=1', 13, in_escaped_json=False
          ),
          (16, "[REDACTED]"),
      )

    with self.subTest(scaling="chain_4k_spaced_q_abort"):
      payload = (
          'Cookie: sid=FirstSecret; "q 0"; '
          + ('"q_next", [note], ' * 4000)
          + '"b"; prose'
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertNotIn("FirstSecret", out)
      self.assertIn('"q 0"; "q_next", [note]', out)
      self.assertIn('"b"; prose', out)
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="chain_4k_single_q_semi_expired"):
      payload = (
          "Cookie: sid=FirstCanary; "
          + ('"HopTok", ' * 3999)
          + '"LastTok"; expired'
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertEqual(out, "Cookie: [REDACTED]; expired")
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="chain_4k_semi_q_container_secret"):
      payload = (
          "Cookie: sid=FirstCanary; "
          + ('"HopTok", {"u":1}, ' * 2000)
          + "other=SecondCanary"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertEqual(out, "Cookie: [REDACTED]")
      self.assertLess(elapsed, 2.5)

  def _assert_cookie_four_mode_matrix(self, cases):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    pad_585k = "p" * 585_000
    post2048_items = [{"k": "v"}] * 2100

    for (
        name,
        text,
        expected,
        forbidden,
        required,
        inline_585k,
    ) in cases:
      for mode in ("raw", "small_json", "585k_json", "post2048_json"):
        with self.subTest(case=name, mode=mode):
          if mode == "raw":
            payload = text
          elif mode == "small_json":
            payload = json.dumps({"status": "CARD_EXPIRED", "msg": text})
          elif mode == "585k_json":
            if inline_585k:
              payload = json.dumps(
                  {"status": "CARD_EXPIRED", "msg": pad_585k + text}
              )
            else:
              payload = json.dumps(
                  {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
              )
          else:
            payload = json.dumps(
                {
                    "status": "CARD_EXPIRED",
                    "items": post2048_items,
                    "msg": text,
                }
            )
          scrubbed = scrub_sensitive_text(payload)
          if mode == "raw":
            decoded = scrubbed
          else:
            parsed = json.loads(scrubbed)
            self.assertEqual(parsed["status"], "CARD_EXPIRED")
            decoded = parsed["msg"]
            if mode == "585k_json" and inline_585k:
              self.assertTrue(decoded.startswith(pad_585k))
              decoded = decoded[len(pad_585k) :]
          if expected is not None:
            self.assertEqual(decoded, expected)
          for tok in forbidden:
            self.assertNotIn(tok, scrubbed)
            self.assertNotIn(tok, decoded)
          for tok in required:
            self.assertIn(tok, decoded)

  def test_scrubber_cookie_bool_attrs_prose_json_quoted_cards_and_diag_loops(
      self,
  ):
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    _assert_four_mode_matrix = self._assert_cookie_four_mode_matrix

    chain_cases = (
        (
            "sc_see_docs_httponly",
            'Set-Cookie: sid=FirstSecret, "see docs"; HttpOnly',
            'Set-Cookie: [REDACTED], "see docs"; HttpOnly',
            ("FirstSecret",),
            ('"see docs"; HttpOnly',),
            True,
        ),
        (
            "sc_see_docs_secure",
            'Set-Cookie: sid=FirstSecret, "see docs"; Secure',
            'Set-Cookie: [REDACTED], "see docs"; Secure',
            ("FirstSecret",),
            ('"see docs"; Secure',),
            True,
        ),
        (
            "sc_semi_see_docs_httponly",
            'Set-Cookie: sid=FirstSecret; "see docs"; HttpOnly',
            'Set-Cookie: [REDACTED]; "see docs"; HttpOnly',
            ("FirstSecret",),
            ('"see docs"; HttpOnly',),
            True,
        ),
        (
            "sc_see_docs_httponly_other",
            'Set-Cookie: sid=FirstSecret, "see docs"; HttpOnly; other=SecondSecret',
            "Set-Cookie: [REDACTED]",
            ("FirstSecret", "SecondSecret"),
            (),
            True,
        ),
        (
            "dict_retry_expired_other",
            'Cookie: sid=FirstCanary; {"message": "retry later"}; expired; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "retry later"}; expired; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            ('{"message": "retry later"}; expired;',),
            True,
        ),
        (
            "brack_retry_expired_other",
            "Cookie: sid=FirstCanary; [note: retry later]; expired; other=SecondCanary",
            "Cookie: [REDACTED]; [note: retry later]; expired; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[note: retry later]; expired;",),
            True,
        ),
        (
            "brack_card_tok_expired_other",
            "Cookie: sid=FirstCanary; [CARD_EXPIRED token=SecretVal]; expired; other=SecondCanary",
            "Cookie: [REDACTED]; [CARD_EXPIRED token=[REDACTED]]; expired; [REDACTED]",
            ("FirstCanary", "SecretVal", "SecondCanary"),
            ("[CARD_EXPIRED token=[REDACTED]]; expired;",),
            True,
        ),
        (
            "paren_card_note_expired_other",
            "Cookie: sid=FirstCanary; (status=CARD_EXPIRED; note: retry); expired; other=SecondCanary",
            "Cookie: [REDACTED]; (status=CARD_EXPIRED; note: retry); expired; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("(status=CARD_EXPIRED; note: retry); expired;",),
            True,
        ),
        (
            "expired_unauth_other",
            "Cookie: sid=FirstCanary; expired; unauthorized; other=SecondCanary",
            "Cookie: [REDACTED]; expired; unauthorized; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("; expired; unauthorized;",),
            True,
        ),
        (
            "multi_paren_other",
            "Cookie: sid=FirstCanary; (note one); (note two); (note three); other=SecondCanary",
            "Cookie: [REDACTED]; (note one); (note two); (note three); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("(note one); (note two); (note three);",),
            True,
        ),
        (
            "lead_meta_card_sid",
            "Cookie: [meta]; CARD_EXPIRED; sid=SecretCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            ("; CARD_EXPIRED;",),
            True,
        ),
        (
            "lead_meta_expired_sid",
            "Cookie: [meta]; expired; sid=SecretCanary",
            "Cookie: [REDACTED]; expired; [REDACTED]",
            ("SecretCanary",),
            ("; expired;",),
            True,
        ),
        (
            "ctrl_multi_paren_eol",
            "Cookie: sid=FirstCanary; (note one); (note two); (note three)",
            "Cookie: [REDACTED]; (note one); (note two); (note three)",
            ("FirstCanary",),
            ("(note one); (note two); (note three)",),
            True,
        ),
        (
            "ctrl_expired_unauth_eol",
            "Cookie: sid=FirstCanary; expired; unauthorized",
            "Cookie: [REDACTED]; expired; unauthorized",
            ("FirstCanary",),
            ("; expired; unauthorized",),
            True,
        ),
        (
            "ctrl_see_docs_card_eol",
            'Cookie: sid=FirstSecret, "see docs"; CARD_EXPIRED',
            'Cookie: [REDACTED], "see docs"; CARD_EXPIRED',
            ("FirstSecret",),
            ('"see docs"; CARD_EXPIRED',),
            True,
        ),
        (
            "ctrl_meta_card_eol",
            "Cookie: [meta]; CARD_EXPIRED",
            "Cookie: [REDACTED]; CARD_EXPIRED",
            (),
            ("CARD_EXPIRED",),
            True,
        ),
    )
    _assert_four_mode_matrix(chain_cases)

    json_prose_cases = (
        (
            "json_msg_code",
            'Cookie: sid=FirstSecret, {"msg": "plain prose note", "code": 400}',
            'Cookie: [REDACTED], {"msg": "plain prose note", "code": 400}',
            ("FirstSecret",),
            ('"code": 400',),
            True,
        ),
        (
            "json_msg_status_ok",
            'Cookie: sid=FirstSecret, {"msg": "plain prose note", "status": "ok"}',
            'Cookie: [REDACTED], {"msg": "plain prose note", "status": "ok"}',
            ("FirstSecret",),
            ('"status": "ok"',),
            True,
        ),
        (
            "json_msg_nested_ok",
            'Cookie: sid=FirstSecret, {"msg": "plain prose note", "nested": {"status": "ok"}}',
            'Cookie: [REDACTED], {"msg": "plain prose note", "nested": {"status": "ok"}}',
            ("FirstSecret",),
            ('"nested": {"status": "ok"}',),
            True,
        ),
        (
            "json_note_prose",
            'Cookie: sid=FirstSecret, {"note": "plain prose note"}',
            'Cookie: [REDACTED], {"note": "plain prose note"}',
            ("FirstSecret",),
            ('{"note": "plain prose note"}',),
            True,
        ),
        (
            "json_dup_prose",
            'Cookie: sid=FirstSecret, {"msg": "plain note", "msg": "plain two"}',
            None,
            ("FirstSecret",),
            ("plain note", "plain two"),
            True,
        ),
        (
            "json_declined_detail",
            'Cookie: sid=FirstSecret, {"error": "card declined", "detail": "see logs"}',
            'Cookie: [REDACTED], {"error": "card declined", "detail": "see logs"}',
            ("FirstSecret",),
            ('"detail": "see logs"',),
            True,
        ),
        (
            "json_card_secret_other",
            'Cookie: sid=FirstCanary; {"error": "see CARD_EXPIRED details", "secret": "Secret2"}; other=Secret3',
            None,
            ("FirstCanary", "Secret2", "Secret3"),
            ('"see CARD_EXPIRED details"', '"[REDACTED]"'),
            True,
        ),
        (
            "brack_note_retry",
            "Cookie: sid=FirstSecret, [note: retry]",
            "Cookie: [REDACTED], [note: retry]",
            ("FirstSecret",),
            ("[note: retry]",),
            True,
        ),
        (
            "brace_note_retry_expired",
            "Cookie: sid=FirstSecret, {note: retry; status=expired}",
            "Cookie: [REDACTED], {note: retry; status=expired}",
            ("FirstSecret",),
            ("{note: retry; status=expired}",),
            True,
        ),
        (
            "ctrl_json_u_secret",
            'Cookie: sid=FirstSecret, {"u": "SecondCanary"}',
            None,
            ("FirstSecret", "SecondCanary"),
            (),
            True,
        ),
        (
            "ctrl_json_other_secret",
            'Cookie: sid=FirstSecret, {"other": "SecretVal"}',
            None,
            ("FirstSecret", "SecretVal"),
            (),
            True,
        ),
        (
            "ctrl_json_single_tok",
            'Cookie: sid=FirstSecret, {"msg": "SingleTokenSecret"}',
            None,
            ("FirstSecret", "SingleTokenSecret"),
            (),
            True,
        ),
        (
            "ctrl_json_sens_key_prose",
            'Cookie: sid=FirstSecret, {"token": "plain prose note"}',
            None,
            ("FirstSecret", "plain prose note"),
            (),
            True,
        ),
        (
            "ctrl_json_dup_secret",
            'Cookie: sid=FirstSecret, {"msg": "plain note", "msg": "Secret123"}',
            None,
            ("FirstSecret", "Secret123"),
            (),
            True,
        ),
        (
            "ctrl_colon_secret",
            "Cookie: sid=FirstSecret, [k:Secret123]",
            None,
            ("FirstSecret", "Secret123"),
            (),
            True,
        ),
        (
            "ctrl_note_colon_secret",
            "Cookie: sid=FirstSecret, [note: Secret123]",
            None,
            ("FirstSecret", "Secret123"),
            (),
            True,
        ),
    )
    _assert_four_mode_matrix(json_prose_cases)

    quoted_card_and_url_cases = (
        (
            "brace_quoted_tok_card",
            'Cookie: sid=FirstSecret,{see detail token="LeakMe"; status=CARD_EXPIRED}',
            'Cookie: [REDACTED],{see detail token="[REDACTED]"; status=CARD_EXPIRED}',
            ("FirstSecret", "LeakMe"),
            ('token="[REDACTED]"; status=CARD_EXPIRED',),
            True,
        ),
        (
            "brack_quoted_tok_card",
            'Cookie: sid=FirstSecret, [see detail token="LeakMe"; CARD_EXPIRED]',
            'Cookie: [REDACTED], [see detail token="[REDACTED]"; CARD_EXPIRED]',
            ("FirstSecret", "LeakMe"),
            ('token="[REDACTED]"; CARD_EXPIRED]',),
            True,
        ),
        (
            "brace_card_quoted_tok_other",
            'Cookie: sid=FirstSecret, {see CARD_EXPIRED; "token": "LeakMe"}; other=SecondSecret',
            None,
            ("FirstSecret", "LeakMe", "SecondSecret"),
            ("CARD_EXPIRED", '"[REDACTED]"'),
            True,
        ),
        (
            "brack_quoted_card_other",
            'Cookie: sid=FirstCanary, [see "CARD_EXPIRED" details]; other=Secret2',
            'Cookie: [REDACTED], [see "CARD_EXPIRED" details]; [REDACTED]',
            ("FirstCanary", "Secret2"),
            ('[see "CARD_EXPIRED" details];',),
            True,
        ),
        (
            "brack_quoted_card_status",
            'Cookie: sid=FirstCanary, [see "CARD_EXPIRED" details]; status=CARD_EXPIRED',
            'Cookie: [REDACTED], [see "CARD_EXPIRED" details]; status=CARD_EXPIRED',
            ("FirstCanary",),
            ('[see "CARD_EXPIRED" details]; status=CARD_EXPIRED',),
            True,
        ),
        (
            "list_card_bearer_other",
            'Cookie: sid=FirstCanary; ["CARD_EXPIRED", "Authorization: Bearer Sec2"]; other=Secret3',
            None,
            ("FirstCanary", "Sec2", "Secret3"),
            ("CARD_EXPIRED", "[REDACTED]"),
            True,
        ),
        (
            "compact_paren_http",
            "Cookie: sid=FirstCanary,(http://example.com)",
            "Cookie: [REDACTED],(http://example.com)",
            ("FirstCanary",),
            (",(http://example.com)",),
            True,
        ),
        (
            "compact_paren_userinfo_http",
            "Cookie: sid=FirstCanary,(see http://user:SecretPass@example.com)",
            "Cookie: [REDACTED],(see http://user:[REDACTED]@example.com)",
            ("FirstCanary", "SecretPass"),
            (",(see http://user:[REDACTED]@example.com)",),
            True,
        ),
    )
    _assert_four_mode_matrix(quoted_card_and_url_cases)

    diag_loop_cases = (
        (
            "card_foo_other",
            'Cookie: sid=FirstCanary,"unclosed; CARD_EXPIRED foo; other=Secret2',
            'Cookie: [REDACTED],"unclosed; CARD_EXPIRED foo; other=Secret2',
            ("FirstCanary",),
            ('"unclosed; CARD_EXPIRED foo; other=Secret2',),
            True,
        ),
        (
            "card_tab_other",
            r'Cookie: sid=FirstCanary,"unclosed; CARD_EXPIRED\ttok; other=Secret2',
            r'Cookie: [REDACTED],"unclosed; CARD_EXPIRED\ttok; other=Secret2',
            ("FirstCanary",),
            (r'"unclosed; CARD_EXPIRED\ttok; other=Secret2',),
            False,
        ),
        (
            "sc_httponly_eol",
            'Set-Cookie: sid=FirstCanary,"unclosed; HttpOnly',
            'Set-Cookie: [REDACTED],"unclosed; HttpOnly',
            ("FirstCanary",),
            ('"unclosed; HttpOnly',),
            True,
        ),
        (
            "sc_httponly_other",
            'Set-Cookie: sid=FirstCanary,"unclosed; HttpOnly; other=Secret2',
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "Secret2"),
            (),
            True,
        ),
        (
            "card_semi_other",
            'Cookie: sid=FirstCanary,"unclosed; CARD_EXPIRED; other=Secret2',
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("FirstCanary", "Secret2"),
            ("; CARD_EXPIRED;",),
            True,
        ),
        (
            "expired_semi_other",
            'Cookie: sid=FirstCanary,"unclosed; expired; other=Secret2',
            "Cookie: [REDACTED]; expired; [REDACTED]",
            ("FirstCanary", "Secret2"),
            ("; expired;",),
            True,
        ),
        (
            "ctrl_nospace_status_card",
            'Cookie: sid=FirstSecret,"unclosed_nospace; status=CARD_EXPIRED',
            'Cookie: [REDACTED],"unclosed_nospace; status=CARD_EXPIRED',
            ("FirstSecret",),
            ('"unclosed_nospace; status=CARD_EXPIRED',),
            True,
        ),
    )
    _assert_four_mode_matrix(diag_loop_cases)

    with self.subTest(raw="esc_json_quoted_card_pw"):
      payload = (
          '{"log": "Cookie: sid=FirstCanary, [see CARD_EXPIRED,'
          ' \\"password\\": \\"Secret2\\"]; other=Secret3"}'
      )
      self.assertEqual(
          scrub_sensitive_text(payload),
          '{"log":"Cookie: [REDACTED], [see CARD_EXPIRED,'
          ' \\"password\\": \\"[REDACTED]\\"]; [REDACTED]"}',
      )

    with self.subTest(raw="multiline_card_raw_json"):
      payload = (
          r'{"log": "Cookie: sid=FirstCanary;'
          r' [see CARD_EXPIRED\nfoo]; other=Secret3"}'
      )
      self.assertEqual(
          scrub_sensitive_text(payload),
          '{"log":"Cookie: [REDACTED];'
          ' [see CARD_EXPIRED\\nfoo]; other=Secret3"}',
      )

    with self.subTest(fallback="multiline_card_raw_json"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k
                  + " Cookie: sid=FirstCanary; [see CARD_EXPIRED\nfoo];"
                  " other=Secret3"
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertNotIn("FirstCanary", out)
      self.assertIn("CARD_EXPIRED", parsed["log"])
      self.assertIn("other=Secret3", parsed["log"])

    with self.subTest(raw="unclosed_single_line_card_other"):
      payload = (
          'Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED";'
          " other=SecondCanary"
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)

    with self.subTest(fallback="unclosed_single_line_card_other"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k
                  + ' Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED";'
                  " other=SecondCanary"
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)

    with self.subTest(raw="unclosed_multiline_card_other"):
      payload = (
          'Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED";'
          " other=SecondCanary\nnext line"
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)
      self.assertIn("\nnext line", out)

    with self.subTest(fallback="unclosed_multiline_card_other"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k
                  + ' Cookie: sid=FirstCanary; {"error":"CARD_EXPIRED";'
                  " other=SecondCanary\nnext line"
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)
      self.assertIn("\nnext line", parsed["log"])

    with self.subTest(raw="unclosed_multiline_card_json_pair"):
      payload = (
          'Cookie: sid=FirstCanary; [see CARD_EXPIRED, "u": "LeakMe"\nfoo]'
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("LeakMe", out)

    with self.subTest(fallback="unclosed_multiline_card_json_pair"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k + ' Cookie: sid=FirstCanary; [see CARD_EXPIRED, "u":'
                  ' "LeakMe"\nfoo]'
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("LeakMe", out)

    with self.subTest(raw="dict_card_smuggling_comma"):
      payload = 'Cookie: {"error": "CARD_EXPIRED, xs=Secret"}; sid=OuterSid'
      out = scrub_sensitive_text(payload)
      self.assertNotIn("Secret", out)
      self.assertNotIn("OuterSid", out)
      self.assertIn('{"error": "[REDACTED]"}', out)

    with self.subTest(fallback="dict_card_smuggling_comma"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k + ' Cookie: {"error": "CARD_EXPIRED, xs=Secret"};'
                  " sid=OuterSid"
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("Secret", out)
      self.assertNotIn("OuterSid", out)

    with self.subTest(raw="dict_card_smuggling_long_tok"):
      payload = (
          'Cookie: {"error": "CARD_EXPIRED MySecretSessionValue123"};'
          " sid=OuterSid"
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("MySecretSessionValue123", out)
      self.assertNotIn("OuterSid", out)
      self.assertIn('{"error": "[REDACTED]"}', out)

    with self.subTest(fallback="dict_card_smuggling_long_tok"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k + ' Cookie: {"error": "CARD_EXPIRED'
                  ' MySecretSessionValue123"}; sid=OuterSid'
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("MySecretSessionValue123", out)
      self.assertNotIn("OuterSid", out)

    with self.subTest(raw="dict_card_embedded_bearer"):
      payload = (
          'Cookie: sid=FirstCanary; {"error": "see CARD_EXPIRED Bearer'
          ' SecretToken123"}; other=Secret3'
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecretToken123", out)
      self.assertNotIn("Secret3", out)
      self.assertIn("see CARD_EXPIRED", out)
      self.assertIn("[REDACTED]", out)

    with self.subTest(fallback="dict_card_embedded_bearer"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k
                  + ' Cookie: sid=FirstCanary; {"error": "see CARD_EXPIRED'
                  ' Bearer SecretToken123"}; other=Secret3'
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecretToken123", out)
      self.assertNotIn("Secret3", out)
      self.assertIn("see CARD_EXPIRED", parsed["log"])
      self.assertIn("[REDACTED]", parsed["log"])

    with self.subTest(raw="dict_card_embedded_auth_bearer"):
      payload = (
          'Cookie: sid=FirstCanary; {"error": "see CARD_EXPIRED'
          ' Authorization: Bearer Sec2"}; other=Secret3'
      )
      out = scrub_sensitive_text(payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("Sec2", out)
      self.assertNotIn("Secret3", out)
      self.assertIn("see CARD_EXPIRED", out)
      self.assertIn("[REDACTED]", out)

    with self.subTest(fallback="dict_card_embedded_auth_bearer"):
      pad_585k = "x" * 585_000
      payload = json.dumps(
          {
              "log": (
                  pad_585k
                  + ' Cookie: sid=FirstCanary; {"error": "see CARD_EXPIRED'
                  ' Authorization: Bearer Sec2"}; other=Secret3'
              )
          }
      )
      out = scrub_sensitive_text(payload)
      parsed = json.loads(out)
      self.assertIn("log", parsed)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("Sec2", out)
      self.assertNotIn("Secret3", out)
      self.assertIn("see CARD_EXPIRED", parsed["log"])
      self.assertIn("[REDACTED]", parsed["log"])

    with self.subTest(scaling="chain_4k_paren_other"):
      payload = (
          "Cookie: sid=FirstCanary"
          + "".join(f"; (note {i})" for i in range(4000))
          + "; other=SecondCanary"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)
      self.assertIn("(note 3999); [REDACTED]", out)
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="chain_4k_paren_eol"):
      payload = "Cookie: sid=FirstCanary" + "".join(
          f"; (note {i})" for i in range(4000)
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertNotIn("FirstCanary", out)
      self.assertIn("(note 3999)", out)
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="chain_4k_expired_other"):
      payload = (
          "Cookie: sid=FirstCanary"
          + ("; expired" * 4000)
          + "; other=SecondCanary"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)
      self.assertTrue(out.endswith("; expired; [REDACTED]"))
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="chain_4k_expired_eol"):
      payload = "Cookie: sid=FirstCanary" + ("; expired" * 4000)
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertNotIn("FirstCanary", out)
      self.assertTrue(out.endswith("; expired; expired"))
      self.assertLess(elapsed, 2.5)

  def test_scrubber_set_cookie_lead_flags_repr_containers_and_diag_kv(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    set_cookie_lead_cases = (
        (
            "sc_lead_bracket_custom_quote",
            'Set-Cookie: [k0], Custom0, "q 0"; sid=SecretCanary',
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_bracket_semi_httponly",
            "Set-Cookie: [k0]; HttpOnly; sid=SecretCanary",
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_bracket_comma_httponly",
            "Set-Cookie: [k0], HttpOnly; sid=SecretCanary",
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_bracket_semi_custom",
            "Set-Cookie: [k0]; Custom0; sid=SecretCanary",
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_redacted_httponly_comma_pair",
            "Set-Cookie: [REDACTED]; HttpOnly, other=SecondCanary",
            "Set-Cookie: [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "sc_lead_redacted_secure_path_comma_pair",
            "Set-Cookie: [REDACTED]; Secure; Path=/, other=SecondCanary",
            "Set-Cookie: [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "sc_lead_json_secret_discard_comma_pair",
            'Set-Cookie: {"sid": "FirstCanary"}; Discard, other=SecondCanary',
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "sc_lead_card_expired_httponly_comma_pair",
            "Set-Cookie: CARD_EXPIRED; HttpOnly, other=SecondCanary",
            "Set-Cookie: CARD_EXPIRED; [REDACTED]",
            ("SecondCanary",),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "sc_lead_custom_quote_pair",
            'Set-Cookie: Custom0, "q 0"; sid=SecretCanary',
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_httponly_quote_pair",
            'Set-Cookie: HttpOnly, "q 0"; sid=SecretCanary',
            "Set-Cookie: [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "sc_lead_httponly_card_expired_pair",
            "Set-Cookie: HttpOnly; CARD_EXPIRED; sid=SecretCanary",
            "Set-Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "sc_lead_json_card_expired_httponly_pair",
            'Set-Cookie: {"error": "CARD_EXPIRED"}; HttpOnly; sid=SecretCanary',
            'Set-Cookie: {"error": "CARD_EXPIRED"}; [REDACTED]',
            ("SecretCanary",),
            ('{"error": "CARD_EXPIRED"}',),
            False,
        ),
        (
            "sc_control_card_expired_httponly_eol",
            "Set-Cookie: CARD_EXPIRED; HttpOnly",
            "Set-Cookie: CARD_EXPIRED; HttpOnly",
            (),
            ("CARD_EXPIRED", "HttpOnly"),
            False,
        ),
        (
            "sc_control_see_docs_httponly_eol",
            'Set-Cookie: sid=FirstSecret, "see docs"; HttpOnly',
            'Set-Cookie: [REDACTED], "see docs"; HttpOnly',
            ("FirstSecret",),
            ('"see docs"; HttpOnly',),
            False,
        ),
        (
            "cookie_lead_paren_preserves_sep",
            "Cookie: (foo=SecretCookieVal; CARD_EXPIRED); sid=SecondSecret",
            "Cookie: [REDACTED]; [REDACTED]",
            ("SecretCookieVal", "SecondSecret"),
            (),
            False,
        ),
        (
            "cookie_lead_brackets_preserve_commas",
            "Cookie: [k1], [k2], other=Secret",
            "Cookie: [REDACTED], [REDACTED], [REDACTED]",
            ("Secret",),
            (),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(set_cookie_lead_cases)

    repr_and_kv_cases = (
        (
            "cookie_repr_list_mixed_diag",
            "Cookie: sid=FirstCanary; ['SecondCanary', 'CARD_EXPIRED']; "
            "third=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "cookie_repr_dict_mixed_diag",
            "Cookie: sid=FirstCanary, {'other': 'SecondCanary', "
            "'status': 'CARD_EXPIRED'}",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "cookie_repr_list_after_comma",
            "Cookie: prefs=1,['SecondCanary', 'CARD_EXPIRED']",
            None,
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "cookie_repr_dict_token_and_other",
            "Cookie: sid=FirstCanary; {'token': 'Secret1', "
            "'other': 'SecondCanary', 'err': 'CARD_EXPIRED'}; third=ThirdCanary",
            None,
            ("FirstCanary", "Secret1", "SecondCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "cookie_bracket_quoted_other_kv",
            'Cookie: sid=FirstCanary; [other="SecondCanary"; CARD_EXPIRED]; '
            "third=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "cookie_bracket_bare_other_kv",
            "Cookie: sid=FirstCanary; [other=SecondCanary; CARD_EXPIRED]; "
            "third=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "cookie_paren_bare_other_kv",
            "Cookie: sid=FirstCanary, (other=SecondCanary; CARD_EXPIRED); "
            "third=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "cookie_contraction_dont_preserved",
            "Cookie: sid=FirstCanary; [don't retry after CARD_EXPIRED]; "
            "third=ThirdCanary",
            "Cookie: [REDACTED]; [don't retry after CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "ThirdCanary"),
            ("[don't retry after CARD_EXPIRED]",),
            False,
        ),
        (
            "cookie_contraction_its_preserved",
            "Cookie: sid=FirstCanary; [it's CARD_EXPIRED]; third=ThirdCanary",
            "Cookie: [REDACTED]; [it's CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "ThirdCanary"),
            ("[it's CARD_EXPIRED]",),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(repr_and_kv_cases)

    diag_kv_and_multiline_cases = (
        (
            "cookie_json_error_card_expired_token",
            'Cookie: sid=1; {"error": "CARD_EXPIRED, token=Secret1"}; '
            "other=Secret3",
            None,
            ("Secret1", "Secret3"),
            ("CARD_EXPIRED, token=[REDACTED]",),
            False,
        ),
        (
            "cookie_json_error_card_expired_status_preserved",
            'Cookie: sid=1; {"error": "CARD_EXPIRED; status=expired"}; '
            "other=Secret3",
            'Cookie: [REDACTED]; {"error": "CARD_EXPIRED; status=expired"}; '
            "[REDACTED]",
            ("Secret3",),
            ('{"error": "CARD_EXPIRED; status=expired"}',),
            False,
        ),
        (
            "cookie_json_error_card_expired_other_kv",
            'Cookie: sid=1; {"error": "CARD_EXPIRED, other=SecondCanary"}; '
            "other=Secret3",
            'Cookie: [REDACTED]; {"error": "[REDACTED]"}; [REDACTED]',
            ("SecondCanary", "Secret3"),
            ('{"error": "[REDACTED]"}',),
            False,
        ),
        (
            "cookie_json_error_card_expired_session_val",
            'Cookie: sid=1; {"error": "CARD_EXPIRED; '
            'MySecretSessionValue123"}; other=Secret3',
            'Cookie: [REDACTED]; {"error": "[REDACTED]"}; [REDACTED]',
            ("MySecretSessionValue123", "Secret3"),
            ('{"error": "[REDACTED]"}',),
            False,
        ),
        (
            "cookie_multiline_bracket_stops_at_newline",
            "Cookie: sid=1; [error: CARD_EXPIRED\nfoo]; other=Secret3",
            "Cookie: [REDACTED]; [error: CARD_EXPIRED\nfoo]; other=Secret3",
            ("sid=1",),
            ("[error: CARD_EXPIRED\nfoo]; other=Secret3",),
            False,
        ),
        (
            "cookie_multiline_bracket_token_redacted",
            "Cookie: sid=1; [token: Secret123\nfoo]; other=Secret3",
            None,
            ("sid=1", "Secret123"),
            ("[REDACTED]",),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(diag_kv_and_multiline_cases)

    with self.subTest(case="raw_escaped_json_multiline_bracket"):
      raw_json = (
          r'{"log": "Cookie: sid=1; [error: CARD_EXPIRED\nfoo]; other=Secret3"}'
      )
      scrubbed = scrub_sensitive_text(raw_json)
      parsed = json.loads(scrubbed)
      self.assertNotIn("sid=1", scrubbed)
      self.assertEqual(
          parsed["log"],
          "Cookie: [REDACTED]; [error: CARD_EXPIRED\nfoo]; other=Secret3",
      )

    with self.subTest(case="raw_escaped_json_multiline_bracket_token"):
      raw_json = (
          r'{"log": "Cookie: sid=1; [token: Secret123\nfoo]; other=Secret3"}'
      )
      scrubbed = scrub_sensitive_text(raw_json)
      parsed = json.loads(scrubbed)
      self.assertNotIn("sid=1", scrubbed)
      self.assertNotIn("Secret123", scrubbed)
      self.assertNotIn("Secret123", parsed["log"])

    with self.subTest(scaling="set_cookie_4k_alt_cont_flag_quote"):
      payload = (
          "Set-Cookie: "
          + ", ".join(f'[k{i}], Custom{i}, "q {i}"' for i in range(4000))
          + "; sid=SecretCanary"
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      self.assertEqual(out, "Set-Cookie: [REDACTED]")
      self.assertNotIn("SecretCanary", out)
      self.assertLess(elapsed, 2.5)

    with self.subTest(scaling="set_cookie_585k_alt_2k"):
      header = (
          "Set-Cookie: "
          + ", ".join(f'[k{i}], Custom{i}, "q {i}"' for i in range(2000))
          + "; sid=SecretCanary"
      )
      payload = json.dumps(
          {"status": "CARD_EXPIRED", "pad": "p" * 585_000, "msg": header}
      )
      out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
      parsed = json.loads(out)
      self.assertEqual(parsed["status"], "CARD_EXPIRED")
      decoded = parsed["msg"]
      self.assertNotIn("SecretCanary", out)
      self.assertNotIn("SecretCanary", decoded)
      self.assertTrue(decoded.endswith("Set-Cookie: [REDACTED]"))
      self.assertLess(elapsed, 8.0)

  def test_scrubber_cookie_prefixed_literals_repr_and_diag_precedence(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    prefixed_and_possessive_cases = [
        (
            "dict_bytes_literal",
            "Cookie: a={'k': b'FirstCanary'}; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "list_bytes_semicolon",
            "Cookie: a=[b'foo;bar']; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("foo", "SecondCanary"),
            (),
            False,
        ),
        (
            "standalone_list_bytes_literal",
            "Cookie: [b'FirstCanary']; other=SecondCanary",
            "Cookie: [REDACTED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "dict_raw_bytes_literal",
            "Cookie: a={'k': rb'FirstCanary'}; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "paren_plural_possessive_diag",
            "Cookie: sid=FirstCanary; "
            "(users' session expired: CARD_EXPIRED); other=SecondCanary",
            "Cookie: [REDACTED]; "
            "(users' session expired: CARD_EXPIRED); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "bracket_plural_possessive_diag",
            "Cookie: sid=FirstCanary; "
            "[users' CARD_EXPIRED]; third=ThirdCanary",
            "Cookie: [REDACTED]; [users' CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "bracket_contraction_note_diag",
            "Cookie: sid=FirstCanary; "
            "[note: won't retry after CARD_EXPIRED]; third=ThirdCanary",
            "Cookie: [REDACTED]; "
            "[note: won't retry after CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "ThirdCanary"),
            (),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(prefixed_and_possessive_cases)

    repr_and_kv_cases = [
        (
            "comma_tuple_repr",
            "Cookie: prefs=1,('SecondCanary', 'CARD_EXPIRED')",
            None,
            ("SecondCanary",),
            ("[REDACTED]",),
            False,
        ),
        (
            "single_quoted_tuple_repr",
            "Cookie: sid=FirstCanary; "
            "('SecondCanary', 'CARD_EXPIRED'); next=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "double_quoted_tuple_repr",
            "Cookie: sid=FirstCanary; "
            '("SecondCanary", "CARD_EXPIRED"); next=ThirdCanary',
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "int_first_list_repr",
            "Cookie: sid=FirstCanary; "
            "[1, 'SecondCanary', 'CARD_EXPIRED']; next=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "int_key_dict_repr",
            "Cookie: sid=FirstCanary; "
            "{0: 'SecondCanary', 1: 'CARD_EXPIRED'}; third=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "unquoted_colon_kv_dict",
            "Cookie: sid=FirstCanary; "
            "{status: CARD_EXPIRED, other: SecondCanary}; next=ThirdCanary",
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "unquoted_eq_kv_dict",
            "Cookie: sid=FirstCanary; "
            "{detail=SecondCanary, status=CARD_EXPIRED}; b=2",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "json_safe_key_rhs_dict",
            "Cookie: sid=FirstCanary; "
            '{"detail": "SecondCanary", "status": "CARD_EXPIRED"}; b=2',
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_non_safe_colon_note",
            "Cookie: sid=FirstCanary; [tok: SecondCanary note]; b=2",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_non_safe_colon_high_entropy_diag",
            "Cookie: sid=FirstCanary; "
            "[tok: HighEntropySecret99X CARD_EXPIRED]; b=2",
            None,
            ("FirstCanary", "HighEntropySecret99X"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_safe_colon_high_entropy_diag",
            "Cookie: sid=FirstCanary; "
            "[note: HighEntropySecret99X CARD_EXPIRED]; b=2",
            None,
            ("FirstCanary", "HighEntropySecret99X"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_safe_colon_note_preserved",
            "Cookie: sid=FirstCanary; [note: see docs]; third=ThirdCanary",
            "Cookie: [REDACTED]; [note: see docs]; [REDACTED]",
            ("FirstCanary", "ThirdCanary"),
            (),
            False,
        ),
        (
            "comma_bracket_safe_colon_note_preserved",
            "Cookie: sid=FirstSecret, [note: retry]",
            "Cookie: [REDACTED], [note: retry]",
            ("FirstSecret",),
            (),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(repr_and_kv_cases)

    with self.subTest(raw="esc_json_bs_sq_non_safe_kv"):
      raw = (
          r'{"log": "Cookie: sid=FirstCanary; '
          r"{\"other\": \"SecondCanary\", \"note\": \"CARD_EXPIRED \'x\"}; "
          r'b=2"}'
      )
      out = scrub_sensitive_text(raw)
      self.assertNotIn("FirstCanary", out)
      self.assertNotIn("SecondCanary", out)
      self.assertIn("[REDACTED]", out)

    diag_precedence_cases = [
        (
            "cookie_bracket_error_dash_diag",
            "Cookie: [client note]; ERROR - CARD_EXPIRED; other=SecondCanary",
            "Cookie: [REDACTED]; ERROR - CARD_EXPIRED; [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "cookie_bracket_failed_colon_diag",
            "Cookie: [client note]; failed: CARD_EXPIRED; other=SecondCanary",
            "Cookie: [REDACTED]; failed: CARD_EXPIRED; [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "set_cookie_discard_error_dash_diag",
            "Set-Cookie: Discard; ERROR - CARD_EXPIRED; other=SecondCanary",
            "Set-Cookie: [REDACTED]; ERROR - CARD_EXPIRED; [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "set_cookie_httponly_error_dash_diag",
            "Set-Cookie: HttpOnly; ERROR - CARD_EXPIRED; other=SecondCanary",
            "Set-Cookie: [REDACTED]; ERROR - CARD_EXPIRED; [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "set_cookie_httponly_comma_diag_before_sid",
            "Set-Cookie: HttpOnly, CARD_EXPIRED; sid=SecretCanary",
            "Set-Cookie: [REDACTED], CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "set_cookie_custom_quoted_comma_diag_before_sid",
            'Set-Cookie: Custom0, "q 0", CARD_EXPIRED; sid=SecretCanary',
            "Set-Cookie: [REDACTED], CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "set_cookie_bracket_comma_diag_before_sid",
            "Set-Cookie: [k0], CARD_EXPIRED; sid=SecretCanary",
            "Set-Cookie: [REDACTED], CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "cookie_bracket_comma_diag_before_sid",
            "Cookie: [k0], CARD_EXPIRED; sid=SecretCanary",
            "Cookie: [REDACTED], CARD_EXPIRED; [REDACTED]",
            ("SecretCanary",),
            (),
            False,
        ),
        (
            "control_set_cookie_httponly_comma_diag",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            (),
            (),
            False,
        ),
        (
            "control_cookie_quoted_note_comma_diag",
            'Cookie: sid=FirstSecret, "see docs", CARD_EXPIRED',
            'Cookie: [REDACTED], "see docs", CARD_EXPIRED',
            ("FirstSecret",),
            (),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(diag_precedence_cases)

  def test_scrubber_cookie_apostrophes_quote_repr_and_comma_failures(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    apostrophe_and_tab_possessive_cases = [
        (
            "bracket_contraction_im",
            (
                "Cookie: sid=FirstCanary; [I'm hitting CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [I'm hitting CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "paren_contraction_im",
            (
                "Cookie: sid=FirstCanary; (I'm hitting CARD_EXPIRED);"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; (I'm hitting CARD_EXPIRED); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "bracket_contraction_ive",
            (
                "Cookie: sid=FirstCanary; [I've retried CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [I've retried CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "bracket_contraction_ill",
            (
                "Cookie: sid=FirstCanary; [I'll retry CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [I'll retry CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "bracket_oclock_apostrophe",
            (
                "Cookie: sid=FirstCanary; [2 o'clock CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [2 o'clock CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "bracket_possessive_tab_separator",
            (
                "Cookie: sid=FirstCanary; [users'\tCARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [users'\tCARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_paren_possessive_prose",
            (
                "Cookie: sid=FirstCanary;"
                " (users' session expired: CARD_EXPIRED); other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED];"
                " (users' session expired: CARD_EXPIRED); [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(apostrophe_and_tab_possessive_cases)

    container_repr_and_digit_key_cases = [
        (
            "nested_list_quoted_canary",
            (
                'Cookie: sid=FirstCanary; [CARD_EXPIRED, ["SecondCanary"]];'
                " other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "paren_space_quoted_canary",
            (
                'Cookie: sid=FirstCanary; (CARD_EXPIRED "SecondCanary");'
                " other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_dash_quoted_canary",
            (
                'Cookie: sid=FirstCanary; [CARD_EXPIRED - "SecondCanary"];'
                " other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_double_quoted_with_apostrophe_canary",
            (
                "Cookie: sid=FirstCanary;"
                " [1, \"Second'Canary\", 'CARD_EXPIRED']; next=ThirdCanary"
            ),
            None,
            ("FirstCanary", "Second", "Canary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_single_quoted_with_double_quote_canary",
            (
                "Cookie: sid=FirstCanary;"
                " [1, 'Second\"Canary', 'CARD_EXPIRED']; next=ThirdCanary"
            ),
            None,
            ("FirstCanary", "Second", "Canary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_spaced_double_quoted_with_apostrophe_canary",
            (
                "Cookie: sid=FirstCanary;"
                " [1, \"foo Second'Canary\", 'CARD_EXPIRED']; next=ThirdCanary"
            ),
            None,
            ("FirstCanary", "Second", "Canary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_possessive_inside_quoted_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' [CARD_EXPIRED, "user\'s_SecondCanary"]; other=ThirdCanary'
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_single_quoted_nested_double_quotes_canary",
            (
                "Cookie: sid=FirstCanary;"
                " [CARD_EXPIRED, '\"SecondCanary\"']; other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_escaped_quotes_canary",
            (
                r"Cookie: sid=FirstCanary; [CARD_EXPIRED, "
                r'"card expired \"SecondCanary\""]; other=ThirdCanary'
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_escaped_quotes_short_token",
            (
                r"Cookie: sid=FirstCanary; [CARD_EXPIRED, "
                r'"card expired \"Tok99\""]; other=ThirdCanary'
            ),
            None,
            ("FirstCanary", "Tok99", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "dict_digit_key_with_canary_value",
            (
                "Cookie: sid=FirstCanary; {0: 1,"
                ' "detail": "CARD_EXPIRED, SecondCanary",'
                ' "status": "CARD_EXPIRED"}; b=2'
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "brace_equals_comma_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' {detail="CARD_EXPIRED, SecondCanary",'
                " status=CARD_EXPIRED}; b=2"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "brace_equals_semicolon_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' {detail="CARD_EXPIRED; SecondCanary",'
                " status=CARD_EXPIRED}; b=2"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "paren_equals_comma_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' (detail="CARD_EXPIRED, SecondCanary",'
                " status=CARD_EXPIRED); b=2"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_digit_item_comma_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' [1, "CARD_EXPIRED, SecondCanary", CARD_EXPIRED]; b=2'
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "list_digit_item_spaced_canary",
            (
                "Cookie: sid=FirstCanary;"
                " [1, \"foo SecondCanary\", 'CARD_EXPIRED']; b=2"
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "tuple_digit_item_comma_canary",
            (
                "Cookie: sid=FirstCanary;"
                ' (1, "CARD_EXPIRED, SecondCanary", CARD_EXPIRED); b=2'
            ),
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "paren_digit_prefixed_cookie_key",
            (
                "Cookie: sid=FirstCanary;"
                " (CARD_EXPIRED; 1P_JAR=SecondCanary); other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_digit_prefixed_cookie_key",
            (
                "Cookie: sid=FirstCanary;"
                " [CARD_EXPIRED; 1P_JAR=SecondCanary]; other=ThirdCanary"
            ),
            None,
            ("FirstCanary", "SecondCanary", "ThirdCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "control_brace_prose_with_token_equals",
            (
                'Cookie: sid=FirstSecret,{see detail token="LeakMe";'
                " status=CARD_EXPIRED}"
            ),
            (
                'Cookie: [REDACTED],{see detail token="[REDACTED]";'
                " status=CARD_EXPIRED}"
            ),
            ("FirstSecret", "LeakMe"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_bracket_prose_with_token_equals",
            (
                "Cookie: sid=FirstSecret,"
                ' [see detail token="LeakMe"; CARD_EXPIRED]'
            ),
            (
                "Cookie: [REDACTED],"
                ' [see detail token="[REDACTED]"; CARD_EXPIRED]'
            ),
            ("FirstSecret", "LeakMe"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_brace_prose_with_json_token",
            (
                "Cookie: sid=FirstSecret,"
                ' {see CARD_EXPIRED; "token": "LeakMe"}; other=SecondSecret'
            ),
            None,
            ("FirstSecret", "LeakMe", "SecondSecret"),
            ("CARD_EXPIRED", '"[REDACTED]"'),
            False,
        ),
        (
            "control_bracket_quoted_diag_prose",
            'Cookie: sid=1, [see "CARD_EXPIRED" details]; other=Secret2',
            'Cookie: [REDACTED], [see "CARD_EXPIRED" details]; [REDACTED]',
            ("Secret2",),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_paren_quoted_diag_prose",
            'Cookie: sid=1, (see "CARD_EXPIRED" details); other=Secret2',
            'Cookie: [REDACTED], (see "CARD_EXPIRED" details); [REDACTED]',
            ("Secret2",),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_bracket_error_code_quoted_diag",
            (
                'Cookie: sid=1, [error code "CARD_EXPIRED" on step 2];'
                " other=Secret2"
            ),
            (
                'Cookie: [REDACTED], [error code "CARD_EXPIRED" on step 2];'
                " [REDACTED]"
            ),
            ("Secret2",),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_brace_unquoted_prose_and_status",
            (
                "Cookie: sid=FirstCanary;"
                " {detail: retry later, status: CARD_EXPIRED};"
                " other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED];"
                " {detail: retry later, status: CARD_EXPIRED}; [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED", "retry later"),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(container_repr_and_digit_key_cases)

    comma_failure_token_cases = [
        (
            "set_cookie_httponly_comma_expired_before_sid",
            "Set-Cookie: HttpOnly, expired; sid=SecretCanary",
            "Set-Cookie: [REDACTED], expired; [REDACTED]",
            ("SecretCanary",),
            ("expired",),
            False,
        ),
        (
            "set_cookie_httponly_comma_unauthorized_before_sid",
            "Set-Cookie: HttpOnly, unauthorized; sid=SecretCanary",
            "Set-Cookie: [REDACTED], unauthorized; [REDACTED]",
            ("SecretCanary",),
            ("unauthorized",),
            False,
        ),
        (
            "set_cookie_redacted_attrs_comma_expired_before_sid",
            (
                "Set-Cookie: [REDACTED]; Secure; Path=/, expired;"
                " sid=SecretCanary"
            ),
            "Set-Cookie: [REDACTED], expired; [REDACTED]",
            ("SecretCanary",),
            ("expired",),
            False,
        ),
        (
            "set_cookie_bracket_comma_expired_before_sid",
            "Set-Cookie: [k0], expired; sid=SecretCanary",
            "Set-Cookie: [REDACTED], expired; [REDACTED]",
            ("SecretCanary",),
            ("expired",),
            False,
        ),
        (
            "set_cookie_bracket_custom_comma_expired_before_sid",
            "Set-Cookie: [k0], Custom0, expired; sid=SecretCanary",
            "Set-Cookie: [REDACTED], expired; [REDACTED]",
            ("SecretCanary",),
            ("expired",),
            False,
        ),
        (
            "cookie_bracket_comma_expired_before_sid",
            "Cookie: [k0], expired; sid=SecretCanary",
            "Cookie: [REDACTED], expired; [REDACTED]",
            ("SecretCanary",),
            ("expired",),
            False,
        ),
        (
            "control_cookie_sid_comma_expired",
            "Cookie: sid=FirstSecret, expired",
            "Cookie: [REDACTED], expired",
            ("FirstSecret",),
            ("expired",),
            False,
        ),
        (
            "control_cookie_sid_comma_expired_prose",
            "Cookie: sid=FirstSecret, expired, prose",
            "Cookie: [REDACTED], expired, prose",
            ("FirstSecret",),
            ("expired", "prose"),
            False,
        ),
        (
            "control_set_cookie_httponly_comma_card_expired",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            (),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "control_set_cookie_httponly_comma_expired",
            "Set-Cookie: HttpOnly, expired",
            "Set-Cookie: HttpOnly, expired",
            (),
            ("expired",),
            False,
        ),
    ]
    self._assert_cookie_four_mode_matrix(comma_failure_token_cases)

    raw_escaped_json = (
        '{"log": "Cookie: sid=1, [see CARD_EXPIRED,'
        ' \\"password\\": \\"Secret2\\"]; other=Secret3"}'
    )
    with self.subTest(case="raw_escaped_json_comma_failure_token"):
      scrubbed_json = scrub_sensitive_text(raw_escaped_json)
      self.assertNotIn("Secret2", scrubbed_json)
      self.assertNotIn("Secret3", scrubbed_json)
      self.assertIn("CARD_EXPIRED", scrubbed_json)
      self.assertEqual(
          json.loads(scrubbed_json)["log"],
          (
              "Cookie: [REDACTED], [see CARD_EXPIRED,"
              ' "password": "[REDACTED]"]; [REDACTED]'
          ),
      )

    for name, chunk in (
        ("escaped_quote_braces", ",{'\\'"),
        ("contraction_quote_braces", ",{don't'"),
    ):
      for count in (2000, 4000):
        payload = "Cookie: a=" + (chunk * count)
        with self.subTest(scaling_case=name, count=count):
          out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
          self.assertEqual(out, "Cookie: [REDACTED]")
          self.assertLess(elapsed, 2.5)

  def test_scrubber_cookie_line_map_cap_parity_trailing_tokens_and_linear_repr(
      self,
  ) -> None:
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    budget_fallback_and_cap_parity_cases = (
        (
            "unclosed_braces_budget_fallback_list_tokens",
            (
                "Cookie: "
                + ("a={; " * 7)
                + "pad="
                + ("x" * 2500)
                + "; tok=[FirstValue, DemoSessionValue]"
            ),
            "Cookie: [REDACTED]",
            ("FirstValue", "DemoSessionValue"),
            (),
            False,
        ),
        (
            "unclosed_braces_budget_fallback_json_prefs",
            (
                "Cookie: "
                + ("a={; " * 7)
                + "pad="
                + ("x" * 2500)
                + '; prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "oversized_unclosed_brace_cap_fallback_json_prefs",
            (
                "Cookie: junk={"
                + ("x" * 65536)
                + '; prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "long_brace_container_cap_parity",
            (
                "Cookie: sid=FirstCanary,{"
                + ("CARD_EXPIRED " * 100)
                + "}; other=SecondCanary"
            ),
            "Cookie: [REDACTED],{" + ("CARD_EXPIRED " * 100) + "}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "long_bracket_container_cap_parity",
            (
                "Cookie: sid=FirstCanary,["
                + ("CARD_EXPIRED " * 100)
                + "]; other=SecondCanary"
            ),
            "Cookie: [REDACTED],[" + ("CARD_EXPIRED " * 100) + "]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "long_paren_container_cap_parity",
            (
                "Cookie: sid=FirstCanary,("
                + ("CARD_EXPIRED " * 100)
                + "); other=SecondCanary"
            ),
            "Cookie: [REDACTED],(" + ("CARD_EXPIRED " * 100) + "); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(budget_fallback_and_cap_parity_cases)

    trailing_unquoted_and_lowercase_contraction_cases = (
        (
            "trailing_unquoted_identifier_after_quoted_value",
            (
                'Cookie: sid=FirstCanary; {detail="CARD_EXPIRED" SecondCanary,'
                " status=CARD_EXPIRED}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "trailing_plus_unquoted_identifier_after_quoted_value",
            (
                'Cookie: sid=FirstCanary; {detail="CARD_EXPIRED" +'
                " SecondCanary, status=CARD_EXPIRED}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "trailing_numeric_token_after_quoted_value",
            (
                'Cookie: sid=FirstCanary; {detail="CARD_EXPIRED" 12345678,'
                " status=CARD_EXPIRED}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "12345678"),
            (),
            False,
        ),
        (
            "trailing_long_token_after_quoted_value",
            (
                'Cookie: sid=FirstCanary; {detail="CARD_EXPIRED"'
                " SecretCanaryToken123456789, status=CARD_EXPIRED}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretCanaryToken123456789"),
            (),
            False,
        ),
        (
            "colon_map_trailing_unquoted_identifier",
            (
                'Cookie: sid=FirstCanary; {0: 1, "detail": "CARD_EXPIRED"'
                ' SecondCanary, "status": "CARD_EXPIRED"}; b=2'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "unquoted_key_colon_map_bare_value_entry",
            (
                'Cookie: sid=FirstCanary; {detail: "CARD_EXPIRED",'
                " SecondCanary, status: CARD_EXPIRED}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "quoted_key_colon_map_bare_value_entry",
            (
                'Cookie: sid=FirstCanary; {0: 1, "detail": "CARD_EXPIRED",'
                ' SecondCanary, "status": "CARD_EXPIRED"}; b=2'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "brace_set_with_unquoted_token",
            (
                "Cookie: sid=FirstCanary;"
                " {CARD_EXPIRED, SecretCanaryToken123456789}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretCanaryToken123456789"),
            (),
            False,
        ),
        (
            "bracket_list_with_unquoted_token",
            "Cookie: sid=FirstCanary; [CARD_EXPIRED, SecondCanary]; b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "paren_tuple_with_unquoted_token",
            "Cookie: sid=FirstCanary; (CARD_EXPIRED, SecondCanary); b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "lowercase_contraction_im_preserved",
            (
                "Cookie: sid=FirstCanary; [i'm seeing CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [i'm seeing CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[i'm seeing CARD_EXPIRED];",),
            False,
        ),
        (
            "lowercase_contraction_ive_preserved",
            (
                "Cookie: sid=FirstCanary; [i've seen CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [i've seen CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[i've seen CARD_EXPIRED];",),
            False,
        ),
        (
            "preserve_brace_prose_with_quoted_token_assignment",
            (
                'Cookie: sid=FirstSecret,{see detail token="LeakMe";'
                " status=CARD_EXPIRED}"
            ),
            (
                'Cookie: [REDACTED],{see detail token="[REDACTED]";'
                " status=CARD_EXPIRED}"
            ),
            ("FirstSecret", "LeakMe"),
            (),
            False,
        ),
        (
            "preserve_bracket_prose_with_password_is",
            (
                "Cookie: sid=FirstSecret, [see CARD_EXPIRED password is"
                " SecretVal]; other=SecondSecret"
            ),
            (
                "Cookie: [REDACTED], [see CARD_EXPIRED password is"
                " [REDACTED]]; [REDACTED]"
            ),
            ("FirstSecret", "SecretVal", "SecondSecret"),
            (),
            False,
        ),
        (
            "preserve_brace_prose_with_unquoted_secret_assignment",
            (
                "Cookie: sid=FirstSecret, {see detail secret=LeakMe;"
                " status=CARD_EXPIRED}"
            ),
            (
                "Cookie: [REDACTED], {see detail secret=[REDACTED];"
                " status=CARD_EXPIRED}"
            ),
            ("FirstSecret", "LeakMe"),
            (),
            False,
        ),
        (
            "preserve_bracket_prose_with_quoted_code_and_details",
            'Cookie: sid=1, [see "CARD_EXPIRED" details]; other=Secret2',
            'Cookie: [REDACTED], [see "CARD_EXPIRED" details]; [REDACTED]',
            ("Secret2",),
            (),
            False,
        ),
        (
            "preserve_paren_prose_with_plural_possessive",
            (
                "Cookie: sid=FirstCanary; (users' session expired:"
                " CARD_EXPIRED); other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; (users' session expired:"
                " CARD_EXPIRED); [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(
        trailing_unquoted_and_lowercase_contraction_cases
    )

    for count in (2000, 4000):
      payload = (
          "Cookie: a=1,{CARD_EXPIRED,"
          + ('"err":"failed",' * count)
          + '"err":"failed"}; b=2'
      )
      with self.subTest(scaling_case="comma_map_linear_repr", count=count):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertEqual(out, "Cookie: [REDACTED]")
        self.assertLess(elapsed, 2.5)

    many_unclosed_payload = (
        "Cookie: "
        + ("a={; " * 4000)
        + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
    )
    with self.subTest(scaling_case="many_unclosed_braces_with_trailing_json"):
      out, elapsed = _timed_scrub_median_sec(
          scrub_sensitive_text, many_unclosed_payload
      )
      self.assertEqual(out, "Cookie: [REDACTED]")
      self.assertNotIn("DemoSessionValue", out)
      self.assertLess(elapsed, 2.5)

  def test_scrubber_cookie_bounded_depth_quote_sync_and_container_allowlist(
      self,
  ):
    import contextvars  # noqa: PLC0415

    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_sensitive_text = te_mod.scrub_sensitive_text
    budget_prefix = ("a={; " * 7) + "pad=" + ("x" * 2500) + "; "

    def _build_nested_cookie_chain(depth: int) -> str:
      inner = "Cookie: sid=SecondCanary"
      for _ in range(depth):
        inner = "{CARD_EXPIRED, Cookie: err=failed, " + inner + "}"
      return inner

    for depth in (6, 8, 10, 50):
      chain = _build_nested_cookie_chain(depth)
      plain_payload = "Cookie: sid=FirstCanary; " + chain + "; b=2"
      prefixed_payload = "Cookie: " + budget_prefix + chain + "; b=2"
      for variant, payload in (
          ("plain", plain_payload),
          ("budget_prefixed", prefixed_payload),
      ):
        with self.subTest(
            nesting_case="single_child_chain",
            depth=depth,
            variant=variant,
        ):
          out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
          self.assertNotIn("SecondCanary", out)
          self.assertNotIn("FirstCanary", out)
          self.assertLess(elapsed, 2.0)

    def _build_binary_cookie_tree(depth: int) -> str:
      node = "Cookie: sid=SecondCanary"
      for _ in range(depth):
        node = "{CARD_EXPIRED, Cookie: err=failed, " + node + ", " + node + "}"
      return "Cookie: sid=FirstCanary; " + node + "; b=2"

    for depth in (4, 6, 7):
      payload = _build_binary_cookie_tree(depth)
      with self.subTest(nesting_case="binary_branching_tree", depth=depth):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertNotIn("SecondCanary", out)
        self.assertNotIn("FirstCanary", out)
        self.assertLess(elapsed, 2.0)

    # Both depths exceed the 5ms process_time floor so 4x scaling is noise-safe.
    chain_5k = (
        "Cookie: sid=FirstCanary; " + _build_nested_cookie_chain(160) + "; b=2"
    )
    chain_20k = (
        "Cookie: sid=FirstCanary; " + _build_nested_cookie_chain(640) + "; b=2"
    )
    _, dt_chain_5k = _timed_scrub_median_sec(scrub_sensitive_text, chain_5k)
    _, dt_chain_20k = _timed_scrub_median_sec(scrub_sensitive_text, chain_20k)
    self.assertLess(dt_chain_20k, 2.5)
    self.assertLess(dt_chain_20k / max(dt_chain_5k, 0.01), 6.0)

    _, dt_tree_small = _timed_scrub_median_sec(
        scrub_sensitive_text, _build_binary_cookie_tree(5)
    )
    _, dt_tree_large = _timed_scrub_median_sec(
        scrub_sensitive_text, _build_binary_cookie_tree(7)
    )
    self.assertLess(dt_tree_large, 2.0)
    self.assertLess(dt_tree_large / max(dt_tree_small, 0.005), 6.0)

    four_mode_cases = (
        (
            "quoted_kv_trailing_mixed_case_token",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; token="Leak1"'
                " DemoSessionValue}"
            ),
            None,
            ("FirstSecret", "Leak1", "DemoSessionValue"),
            ("[REDACTED]",),
            False,
        ),
        (
            "single_quoted_password_trailing_digits",
            (
                "Cookie: sid=FirstSecret, {see CARD_EXPIRED;"
                " password='Leak1' 12345678}"
            ),
            None,
            ("FirstSecret", "Leak1", "12345678"),
            ("[REDACTED]",),
            False,
        ),
        (
            "colon_auth_quoted_trailing_token",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; auth: "Leak1"'
                " DemoSessionValue}"
            ),
            None,
            ("FirstSecret", "Leak1", "DemoSessionValue"),
            ("[REDACTED]",),
            False,
        ),
        (
            "bracket_quoted_token_trailing_value",
            (
                'Cookie: sid=FirstSecret, [see CARD_EXPIRED; token="Leak1"'
                " DemoSessionValue]"
            ),
            None,
            ("FirstSecret", "Leak1", "DemoSessionValue"),
            ("[REDACTED]",),
            False,
        ),
        (
            "quoted_key_quoted_val_trailing_alnum",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; "token": "Leak1"'
                " Tok99}"
            ),
            None,
            ("FirstSecret", "Leak1", "Tok99"),
            ("[REDACTED]",),
            False,
        ),
        (
            "quoted_token_trailing_lower_alnum",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; token="Leak1"'
                " tok12345}"
            ),
            None,
            ("FirstSecret", "Leak1", "tok12345"),
            ("[REDACTED]",),
            False,
        ),
        (
            "quoted_key_unquoted_val_trailing_token",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; "token": Leak1'
                " Tok99}"
            ),
            None,
            ("FirstSecret", "Leak1", "Tok99"),
            ("[REDACTED]",),
            False,
        ),
        (
            "quoted_token_trailing_six_digits",
            (
                'Cookie: sid=FirstSecret, {see CARD_EXPIRED; token="Leak1"'
                " 123456}"
            ),
            None,
            ("FirstSecret", "Leak1", "123456"),
            ("[REDACTED]",),
            False,
        ),
        (
            "semicolon_separated_brace_quoted_token_control",
            (
                'Cookie: sid=FirstSecret, {see detail; token="Leak1";'
                " status=CARD_EXPIRED}"
            ),
            (
                'Cookie: [REDACTED], {see detail; token="[REDACTED]";'
                " status=CARD_EXPIRED}"
            ),
            ("FirstSecret", "Leak1"),
            ("status=CARD_EXPIRED",),
            False,
        ),
        (
            "semicolon_separated_bracket_quoted_token_control",
            (
                'Cookie: sid=FirstSecret, [see detail; token="Leak1";'
                " status=CARD_EXPIRED]"
            ),
            (
                'Cookie: [REDACTED], [see detail; token="[REDACTED]";'
                " status=CARD_EXPIRED]"
            ),
            ("FirstSecret", "Leak1"),
            ("status=CARD_EXPIRED",),
            False,
        ),
        (
            "budget_exhausted_apostrophe_before_prefs",
            (
                "Cookie: "
                + budget_prefix
                + "note=it's; "
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_unclosed_single_quote_before_prefs",
            (
                "Cookie: "
                + budget_prefix
                + "a='unclosed; "
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_escaped_double_quote_before_prefs",
            (
                "Cookie: "
                + budget_prefix
                + 'a="foo\\"bar"; '
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_rfc_digit_apostrophe_before_prefs",
            (
                "Cookie: "
                + budget_prefix
                + "ver=0'1; "
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_prefs_json_value",
            (
                "Cookie: "
                + budget_prefix
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_prefs_and_contraction_tail",
            (
                "Cookie: "
                + budget_prefix
                + 'prefs={"theme": "dark", "visid": "DemoSessionValue"};'
                " note=it's fine"
            ),
            "Cookie: [REDACTED] fine",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "budget_exhausted_apostrophe_name_single_quoted_prefs",
            (
                "Cookie: user=O'Brien; "
                + budget_prefix
                + "prefs={'theme': 'dark', 'visid': 'DemoSessionValue'};"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue", "SecondCanary", "dark}"),
            (),
            False,
        ),
        (
            "outer_paren_plain_inner_group",
            "(Cookie: p1=(foo; sid=FirstCanary) ERROR: CARD_EXPIRED",
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (") ERROR: CARD_EXPIRED",),
            False,
        ),
        (
            "outer_paren_budget_prefixed_inner_group",
            (
                "(Cookie: "
                + budget_prefix
                + "p1=(foo; sid=FirstCanary) ERROR: CARD_EXPIRED"
            ),
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (") ERROR: CARD_EXPIRED",),
            False,
        ),
        (
            "outer_paren_oversized_unclosed_inner_group",
            (
                "(Cookie: p1=(("
                + ("x" * 33_000)
                + "; sid=FirstCanary) ERROR: CARD_EXPIRED"
            ),
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (") ERROR: CARD_EXPIRED",),
            False,
        ),
        (
            "outer_paren_trailing_note_preserved",
            "(Cookie: sid=FirstCanary) (note: CARD_EXPIRED)",
            "(Cookie: [REDACTED]) (note: CARD_EXPIRED)",
            ("FirstCanary",),
            ("(note: CARD_EXPIRED)",),
            False,
        ),
        (
            "outer_paren_mid_container_redacted",
            (
                "(Cookie: sid=FirstCanary; (foo; bar=SecondCanary); c=3)"
                " ERROR: CARD_EXPIRED"
            ),
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary", "SecondCanary"),
            (") ERROR: CARD_EXPIRED",),
            False,
        ),
        (
            "outer_paren_balanced_inner_tuple_redacted",
            "(Cookie: a=(1, 2); b=3) ERROR: CARD_EXPIRED",
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("b=3",),
            (") ERROR: CARD_EXPIRED",),
            False,
        ),
        (
            "oversized_unclosed_brace_escaped_quote_diagnostic",
            (
                "Cookie: p1={{"
                + ("x" * 33_000)
                + '; p2=\\"ok\\"; [CARD_EXPIRED]; other=SecondCanary'
            ),
            None,
            ("SecondCanary",),
            ("[CARD_EXPIRED]",),
            False,
        ),
        (
            "oversized_unclosed_brace_digit_apostrophe_diagnostic",
            (
                "Cookie: p1={{"
                + ("x" * 33_000)
                + "; p2=0'1; [CARD_EXPIRED]; p3=2'3"
            ),
            None,
            (),
            ("[CARD_EXPIRED]",),
            False,
        ),
        (
            "digit_key_upper_hex_secret_in_braces",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, 0: DEADBEEF_CAFE}; b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "DEADBEEF_CAFE"),
            (),
            False,
        ),
        (
            "digit_key_lower_snake_secret_in_parens",
            "Cookie: sid=FirstCanary; (CARD_EXPIRED, 0: my_secret_pw); b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "my_secret_pw"),
            (),
            False,
        ),
        (
            "digit_key_lower_hex_secret_in_brackets",
            "Cookie: sid=FirstCanary; [CARD_EXPIRED, 0: deadbeefcafe]; b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "deadbeefcafe"),
            (),
            False,
        ),
        (
            "digit_key_numeric_secret_in_braces",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, 0: 123456}; b=2",
            "Cookie: [REDACTED]",
            ("FirstCanary", "123456"),
            (),
            False,
        ),
        (
            "upper_snake_secret_in_parens",
            (
                "Cookie: sid=FirstCanary; (CARD_EXPIRED,"
                " MY_SECRET_TOKEN_XYZ); b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "MY_SECRET_TOKEN_XYZ"),
            (),
            False,
        ),
        (
            "digit_key_mixed_with_detail_and_upper_secret",
            (
                "Cookie: sid=FirstCanary; {0: 1, detail: CARD_EXPIRED,"
                " 2: MY_SECRET_TOKEN_XYZ}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "MY_SECRET_TOKEN_XYZ"),
            (),
            False,
        ),
        (
            "comma_preceded_brace_with_upper_secret",
            (
                "Cookie: sid=FirstCanary,{ERROR: CARD_EXPIRED,"
                " MY_SECRET_TOKEN_XYZ}; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "MY_SECRET_TOKEN_XYZ"),
            (),
            False,
        ),
        (
            "bracket_quoted_err_with_upper_secret",
            'Cookie: sid=FirstCanary; ["err MY_SECRET_TOKEN_XYZ"]; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "MY_SECRET_TOKEN_XYZ"),
            (),
            False,
        ),
        (
            "json_brace_upper_secret_key_with_error_val",
            (
                'Cookie: sid=FirstCanary; {"MY_SECRET_KEY_123":'
                ' "hello world error"}; b=2'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "MY_SECRET_KEY_123"),
            (),
            False,
        ),
        (
            "bracket_url_with_upper_secret",
            (
                "Cookie: sid=FirstCanary; [https://docs.example.com/ok"
                " SECRET_KEY_123]; b=2"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SECRET_KEY_123"),
            (),
            False,
        ),
        (
            "preserved_url_diagnostic_control",
            (
                "Cookie: sid=FirstCanary; [see CARD_EXPIRED"
                " https://docs.example.com/ok]; other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; [see CARD_EXPIRED"
                " https://docs.example.com/ok]; [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            ("[see CARD_EXPIRED https://docs.example.com/ok];",),
            False,
        ),
        (
            "preserved_lowercase_contraction_control",
            (
                "Cookie: sid=FirstCanary; (it's showing CARD_EXPIRED);"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; (it's showing CARD_EXPIRED); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("(it's showing CARD_EXPIRED);",),
            False,
        ),
        (
            "preserved_http_diagnostic_control",
            (
                "Cookie: sid=FirstCanary; [HTTP 503 error: CARD_EXPIRED];"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [HTTP 503 error: CARD_EXPIRED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[HTTP 503 error: CARD_EXPIRED];",),
            False,
        ),
    )
    self._assert_cookie_four_mode_matrix(four_mode_cases)

    escaped_cookie_log = (
        "Cookie: "
        + budget_prefix
        + 'a="foo\\"bar"; '
        + 'prefs={"theme": "dark", "visid": "DemoSessionValue"}'
        + " ERROR: CARD_EXPIRED"
    )
    for pad_len in (0, 585_000):
      escaped_doc = {"log": escaped_cookie_log}
      if pad_len:
        escaped_doc["pad"] = "p" * pad_len
      escaped_payload = json.dumps(escaped_doc)
      with self.subTest(escaped_json_pad=pad_len):
        scrubbed = scrub_sensitive_text(escaped_payload)
        parsed = json.loads(scrubbed)
        self.assertNotIn("DemoSessionValue", scrubbed)
        self.assertNotIn("DemoSessionValue", parsed["log"])
        self.assertIn("CARD_EXPIRED", parsed["log"])

    set_cookie_cases = (
        (
            "plain_flags",
            (
                "Set-Cookie: sid=FirstCanary"
                + ("; HttpOnly" * 4000)
                + "; tail=SecondCanary"
            ),
        ),
        (
            "quoted_flags",
            (
                "Set-Cookie: sid=FirstCanary"
                + ('; Path="/"; HttpOnly' * 2000)
                + "; tail=SecondCanary"
            ),
        ),
        (
            "budget_exhaustion_prefix",
            (
                "Set-Cookie: "
                + budget_prefix
                + "sid=FirstCanary"
                + ("; HttpOnly" * 4000)
                + "; tail=SecondCanary"
            ),
        ),
    )
    for case_name, payload in set_cookie_cases:
      with self.subTest(set_cookie_scaling=case_name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertNotIn("FirstCanary", out)
        self.assertNotIn("SecondCanary", out)
        self.assertIn("[REDACTED]", out)
        self.assertLess(elapsed, 2.5)

    scrubber_cvars = [
        (name, obj)
        for name, obj in vars(te_mod).items()
        if isinstance(obj, contextvars.ContextVar)
    ]
    self.assertEqual(len(scrubber_cvars), 5)
    for cvar_name, cvar in scrubber_cvars:
      with self.subTest(context_var=cvar_name):
        self.assertIsNone(cvar.get())

  def test_scrubber_cookie_escaped_quote_outer_paren_diag_words_and_apostrophes(
      self,
  ):
    import contextvars  # noqa: PLC0415

    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_sensitive_text = te_mod.scrub_sensitive_text
    budget_prefix = ("a={; " * 7) + ("pad=" + ("x" * 2500) + "; ")

    cases = [
        (
            "escaped_quote_bracket_token",
            (
                "Cookie: sid=FirstCanary; "
                '[see 5\\" CARD_EXPIRED; token="Leak1"]; '
                "p2=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_brace_token",
            (
                "Cookie: sid=FirstCanary; "
                '{err: \\"CARD_EXPIRED\\", sid: "Leak1"}; '
                "p2=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_url_bracket",
            (
                "Cookie: sid=FirstCanary; "
                '[https://docs.example.com/ok 5\\"]; '
                'p2="Leak1"; p3=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_bracket_diag",
            (
                "Cookie: sid=FirstCanary; "
                '[see 5\\" CARD_EXPIRED]; p2=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_outer_paren_tail",
            (
                "(Cookie: (foo; sid=FirstCanary); "
                'p1=a\\"b; p2=SecondCanary); tail=x\\"'
            ),
            '(Cookie: [REDACTED]; [REDACTED]); tail=x\\"',
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_budget_exhausted_container_map",
            (
                "Cookie: "
                + budget_prefix
                + 'p1=a\\"b; prefs={"theme": "dark", '
                + '"visid": "DemoSessionValue"}; tail=\\"end\\"'
            ),
            "Cookie: [REDACTED]",
            ("DemoSessionValue",),
            (),
            False,
        ),
        (
            "outer_paren_runtime_error_mid_header",
            (
                "RuntimeError(Cookie: sid=FirstCanary; "
                "(CARD_EXPIRED); other=SecondCanary\n)"
            ),
            (
                "RuntimeError(Cookie: [REDACTED]; "
                "(CARD_EXPIRED); [REDACTED]\n)"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "outer_paren_unclosed_mid_header",
            "(Cookie: sid=FirstCanary; (CARD_EXPIRED); other=SecondCanary",
            "(Cookie: [REDACTED]; (CARD_EXPIRED); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "quoted_paren_prefix_mid_header",
            (
                'msg="err (" Cookie: sid=FirstCanary; '
                "(CARD_EXPIRED); other=SecondCanary"
            ),
            'msg="err (" Cookie: [REDACTED]; (CARD_EXPIRED); [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "outer_paren_runtime_error_leading_container",
            (
                "RuntimeError(Cookie: (CARD_EXPIRED); "
                "sid=FirstCanary; other=SecondCanary\n)"
            ),
            "RuntimeError(Cookie: (CARD_EXPIRED); [REDACTED]\n)",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "quoted_paren_prefix_leading_container",
            (
                'msg="err (" Cookie: (CARD_EXPIRED); '
                "sid=FirstCanary; other=SecondCanary"
            ),
            'msg="err (" Cookie: (CARD_EXPIRED); [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "outer_paren_runtime_error_parenthesized_value",
            "RuntimeError(Cookie: a=(x=1,y=2); other=SecondCanary\n)",
            "RuntimeError(Cookie: [REDACTED]\n)",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "outer_paren_runtime_error_set_cookie",
            (
                "RuntimeError(Set-Cookie: sid=FirstCanary; "
                "(CARD_EXPIRED); other=SecondCanary\n)"
            ),
            (
                "RuntimeError(Set-Cookie: [REDACTED]; "
                "(CARD_EXPIRED); [REDACTED]\n)"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "outer_paren_unclosed_inner_paren_error_tail",
            "(Cookie: p1=(foo; sid=FirstCanary) ERROR: CARD_EXPIRED",
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "outer_paren_budget_exhausted_error_tail",
            (
                "(Cookie: "
                + budget_prefix
                + "p1=(foo; sid=FirstCanary) ERROR: CARD_EXPIRED"
            ),
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "outer_paren_large_value_error_tail",
            (
                "(Cookie: p1=(("
                + ("x" * 33000)
                + "; sid=FirstCanary) ERROR: CARD_EXPIRED"
            ),
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "diag_json_service_unavailable",
            (
                "Cookie: sid=FirstCanary; "
                '{"message": "SERVICE UNAVAILABLE", '
                '"status": "CARD_EXPIRED"}; other=SecondCanary'
            ),
            (
                "Cookie: [REDACTED]; "
                '{"message": "SERVICE UNAVAILABLE", '
                '"status": "CARD_EXPIRED"}; [REDACTED]'
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_json_resource_exhausted_message",
            (
                "Cookie: sid=FirstCanary; "
                '{"message": "RESOURCE_EXHAUSTED", '
                '"status": "CARD_EXPIRED"}; other=SecondCanary'
            ),
            (
                "Cookie: [REDACTED]; "
                '{"message": "RESOURCE_EXHAUSTED", '
                '"status": "CARD_EXPIRED"}; [REDACTED]'
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_paren_error_bad_gateway",
            (
                "Cookie: sid=FirstCanary; (error: BAD_GATEWAY); "
                "other=SecondCanary"
            ),
            "Cookie: [REDACTED]; (error: BAD_GATEWAY); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_bracket_resource_exhausted",
            (
                "Cookie: sid=FirstCanary; [RESOURCE_EXHAUSTED]; "
                "other=SecondCanary"
            ),
            "Cookie: [REDACTED]; [RESOURCE_EXHAUSTED]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_paren_service_down",
            (
                "Cookie: sid=FirstCanary; (CARD_EXPIRED, SERVICE DOWN); "
                "other=SecondCanary"
            ),
            "Cookie: [REDACTED]; (CARD_EXPIRED, SERVICE DOWN); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_paren_backend_unavailable",
            (
                "Cookie: sid=FirstCanary; "
                "(CARD_EXPIRED, BACKEND UNAVAILABLE); other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; "
                "(CARD_EXPIRED, BACKEND UNAVAILABLE); [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_brace_long_sensitive_key",
            (
                "Cookie: sid=FirstCanary; "
                "{CARD_EXPIRED, oauth_consumer_client_secret=SecretCanary}; "
                "other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; "
                "{CARD_EXPIRED, oauth_consumer_client_secret=[REDACTED]}; "
                "[REDACTED]"
            ),
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_brace_protocol_and_rate_limit_tokens",
            (
                "Cookie: sid=FirstCanary; {CARD_EXPIRED, http503, tls13, "
                "sha256, utf8, HTTP/1.1, rate-limited}; other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; {CARD_EXPIRED, http503, tls13, "
                "sha256, utf8, HTTP/1.1, rate-limited}; [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diag_json_error_with_token_redacted",
            (
                "Cookie: sid=FirstCanary; "
                '{"error": "BAD_GATEWAY", "token": "Leak1"}; '
                "other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED]; "
                '{"error": "BAD_GATEWAY", "token": "[REDACTED]"}; '
                "[REDACTED]"
            ),
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "neutral_json_ok_redacted",
            (
                "Cookie: sid=FirstCanary; "
                '{"ok": true, "status": "ok"}; other=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "non_diag_err_secret_code_redacted",
            (
                "Cookie: sid=FirstCanary; "
                '{"error": "ERR_SECRET_123"}; other=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "ERR_SECRET_123", "SecondCanary"),
            (),
            False,
        ),
        (
            "neutral_brace_user_name_redacted",
            (
                "Cookie: sid=FirstCanary; "
                "{CARD_EXPIRED, user_name}; other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "user_name", "SecondCanary"),
            (),
            False,
        ),
    ]

    for code in (
        "RESOURCE_EXHAUSTED",
        "BAD_GATEWAY",
        "CONNECTION_REFUSED",
        "INVALID_ARGUMENT",
        "ERR_SSL_VERSION_INTERFERENCE",
        "ERR_NAME_NOT_RESOLVED",
        "HTTP_503",
    ):
      cases.extend(
          (
              (
                  f"diag_json_code_{code.lower()}",
                  (
                      "Cookie: sid=FirstCanary; "
                      f'{{"error": "{code}"}}; other=SecondCanary'
                  ),
                  f'Cookie: [REDACTED]; {{"error": "{code}"}}; [REDACTED]',
                  ("FirstCanary", "SecondCanary"),
                  (),
                  False,
              ),
              (
                  f"diag_brace_code_{code.lower()}",
                  (
                      "Cookie: sid=FirstCanary; "
                      f"{{CARD_EXPIRED, {code}}}; other=SecondCanary"
                  ),
                  f"Cookie: [REDACTED]; {{CARD_EXPIRED, {code}}}; [REDACTED]",
                  ("FirstCanary", "SecondCanary"),
                  (),
                  False,
              ),
          )
      )

    for idx, tok in enumerate(
        (
            "user=O-'Brien",
            "path=a/'b",
            "k=(test)'s",
            "a=foo+'bar",
            "a=foo:'bar",
        )
    ):
      cases.append(
          (
              f"apostrophe_exhausted_budget_{idx}",
              (
                  "Cookie: "
                  + tok
                  + "; "
                  + budget_prefix
                  + "prefs={'theme': 'dark', 'visid': 'DemoSessionValue'}; "
                  + "other=SecondCanary"
              ),
              "Cookie: [REDACTED]",
              ("DemoSessionValue", "SecondCanary"),
              (),
              False,
          )
      )

    for idx, sec in enumerate(
        (
            "my-secret-pw",
            "12345",
            "SECRET",
            "mypass123",
            "12:34 my-secret-pw",
            "abc/def+ghi",
            "BAD_SECRET",
            "INVALID_TOKEN",
        )
    ):
      cases.append(
          (
              f"unquoted_secret_rejected_{idx}",
              (
                  "Cookie: sid=FirstCanary; "
                  f"{{CARD_EXPIRED, {sec}}}; other=SecondCanary"
              ),
              "Cookie: [REDACTED]",
              ("FirstCanary", sec.split()[-1], "SecondCanary"),
              (),
              False,
          )
      )

    self._assert_cookie_four_mode_matrix(cases)

    deep_json_leaves = (
        (
            "escaped_quote_cookie",
            'Cookie: a="tok=FirstCanary\\" ; tail=SecondCanary"',
        ),
        (
            "mismatched_quote_cookie",
            'Cookie: sid=FirstCanary; a="unclosed; tail=SecondCanary',
        ),
    )
    for case_name, leaf in deep_json_leaves:
      with self.subTest(deep_json_nesting=case_name):
        nested = leaf
        for _ in range(31):
          nested = {"n": nested}
        out = scrub_sensitive_text(json.dumps(nested))
        self.assertNotIn("FirstCanary", out)
        self.assertNotIn("SecondCanary", out)
        self.assertIn("[REDACTED]", out)

    scaling_cases = (
        (
            "unclosed_braces_4000",
            "Cookie: " + ("a={; " * 4000) + "sid=FirstCanary",
        ),
        (
            "unclosed_braces_and_quotes_4000",
            "Cookie: " + ("a={; '; " * 2000) + "sid=FirstCanary",
        ),
        (
            "punct_apostrophes_4000",
            "Cookie: " + ("a=O-'Brien; " * 2000) + "sid=FirstCanary",
        ),
    )
    for case_name, payload in scaling_cases:
      with self.subTest(cookie_scaling=case_name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertNotIn("FirstCanary", out)
        self.assertIn("[REDACTED]", out)
        self.assertLess(elapsed, 2.5)

    scrubber_cvars = [
        (name, obj)
        for name, obj in vars(te_mod).items()
        if isinstance(obj, contextvars.ContextVar)
    ]
    self.assertEqual(len(scrubber_cvars), 5)
    for cvar_name, cvar in scrubber_cvars:
      with self.subTest(context_var=cvar_name):
        self.assertIsNone(cvar.get())

  def test_scrubber_cookie_outer_parens_diag_codes_prose_and_64k_scaling(
      self,
  ):
    import contextvars
    import json

    from analytics import trajectory_extractor as te_mod

    scrub_sensitive_text = te_mod.scrub_sensitive_text

    cv_names = sorted(
        k
        for k, v in vars(te_mod).items()
        if isinstance(v, contextvars.ContextVar)
    )
    expected_cv_names = {
        "_NESTED_JSON_BUDGET",
        "_QUOTE_KV_FAIL_UNTIL",
        "_JSON_OBJ_CLOSE_CACHE",
        "_ENCLOSING_CONT_MEMO",
        "_UNQUOTED_SENS_HDR_CACHE",
    }
    self.assertEqual(len(cv_names), 5)
    self.assertEqual(set(cv_names), expected_cv_names)
    for cv_name in cv_names:
      self.assertIsNone(getattr(te_mod, cv_name).get(), cv_name)

    scaling_cases = (
        (
            "local_edq_closed_braces",
            "Cookie: " + ('a={"k":"}"}; ' * 64000) + "sid=SecretCanary",
            ("SecretCanary",),
            2.0,
        ),
        (
            "no_eq_closed_braces_16k",
            "Cookie: sid=FirstCanary; "
            + ('{"k":"}"}; ' * 16000)
            + "other=SecondCanary",
            ("FirstCanary", "SecondCanary"),
            1.0,
        ),
        (
            "no_eq_closed_braces_64k",
            "Cookie: sid=FirstCanary; "
            + ('{"k":"}"}; ' * 64000)
            + "other=SecondCanary",
            ("FirstCanary", "SecondCanary"),
            4.0,
        ),
        (
            "edq_closed_brackets",
            "Cookie: " + ('a=["]"]; ' * 64000) + "sid=SecretCanary",
            ("SecretCanary",),
            2.0,
        ),
        (
            "edq_closed_parens",
            "Cookie: " + ('a=(")"); ' * 64000) + "sid=SecretCanary",
            ("SecretCanary",),
            2.0,
        ),
    )
    for label, payload, forbidden, max_sec in scaling_cases:
      with self.subTest(scaling=label):
        timed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        if isinstance(timed, tuple):
          if isinstance(timed[0], str):
            out, elapsed = timed[0], timed[1]
          else:
            elapsed, out = timed[0], timed[1]
        else:
          elapsed = timed
          out = scrub_sensitive_text(payload)
        for tok in forbidden:
          self.assertNotIn(tok, out)
        self.assertIn("Cookie:", out)
        self.assertLess(elapsed, max_sec)

    diff_samples = (
        r"{\"msg\": \"CARD_EXPIRED\", \"note\": \"}\"}",
        r"{\"message\": \"ETIMEDOUT\", \"status\": \"CARD_EXPIRED\"}",
        r"{\"msg\": \"CARD_EXPIRED\", \"sid\": \"SecretCanary\"}",
    )
    for idx, sample in enumerate(diff_samples):
      with self.subTest(diff_container_end=idx):
        self.assertEqual(
            te_mod._scan_cookie_diag_container_end(
                sample, 0, in_escaped_json=False, cont_end_fn=None
            ),
            te_mod._scan_cookie_diag_container_end(
                sample,
                0,
                in_escaped_json=False,
                cont_end_fn=lambda p, _s=sample: (
                    te_mod._find_cookie_diag_container_end(
                        _s, p, max_len=65536, esc_quote_mode=False
                    )[0]
                ),
            ),
        )

    pad_585k = "INFO: ok\n" * 65000
    pad_2048 = [{"k": "v"}] * 2050
    matrix_cases = (
        (
            "escaped_json_diag_card_expired",
            r"Cookie: sid=FirstCanary; {\"msg\": \"CARD_EXPIRED\", \"note\": \"}\"}; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
        ),
        (
            "escaped_json_diag_etimedout",
            r"Cookie: sid=FirstCanary; {\"message\": \"ETIMEDOUT\", \"note\": \"}\"}; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("ETIMEDOUT",),
        ),
        (
            "escaped_json_diag_secret_key",
            r"Cookie: sid=FirstCanary; {\"msg\": \"CARD_EXPIRED\", \"sid\": \"SecretCanary\"}; other=SecondCanary",
            r"Cookie: [REDACTED]; {\"msg\": \"CARD_EXPIRED\", \"sid\": \"[REDACTED]\"}; [REDACTED]",
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            ("CARD_EXPIRED", "[REDACTED]"),
        ),
        (
            "escaped_json_nondiag_secret_key",
            r"Cookie: sid=FirstCanary; {\"a\": \"}\", \"sid\": \"SecretCanary\"}; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
        ),
        (
            "outer_paren_single_line",
            "(Cookie: a=1, b=(x=1;p2=SecondCanary) ERROR: CARD_EXPIRED",
            "(Cookie: [REDACTED]) ERROR: CARD_EXPIRED",
            ("SecondCanary",),
            (),
        ),
        (
            "outer_paren_multiline_secret",
            "RuntimeError(Cookie: a=1, b=(x=1; secret=Leak1) tail; other=SecondCanary\n)",
            "RuntimeError(Cookie: [REDACTED] tail; other=SecondCanary\n)",
            ("Leak1",),
            (),
        ),
        (
            "outer_paren_multiline_kv",
            "RuntimeError(Cookie: a=1, b=(x=1; y=2) tail; other=SecondCanary\n)",
            "RuntimeError(Cookie: [REDACTED] tail; other=SecondCanary\n)",
            ("x=1", "y=2"),
            (),
        ),
        (
            "brace_cert_authority_invalid",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, ERR_CERT_AUTHORITY_INVALID}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, ERR_CERT_AUTHORITY_INVALID}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "brace_cert_common_name_invalid",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, ERR_CERT_COMMON_NAME_INVALID}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, ERR_CERT_COMMON_NAME_INVALID}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "brace_cert_date_invalid",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, ERR_CERT_DATE_INVALID}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, ERR_CERT_DATE_INVALID}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "brace_http_429",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, HTTP_429_TOO_MANY_REQUESTS}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, HTTP_429_TOO_MANY_REQUESTS}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "brace_deadlock_detected",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, DEADLOCK_DETECTED}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, DEADLOCK_DETECTED}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "json_diag_http_502",
            'Cookie: sid=FirstCanary; {"message": "HTTP_502_BAD_GATEWAY", "status": "CARD_EXPIRED"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "HTTP_502_BAD_GATEWAY", "status": "CARD_EXPIRED"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "json_diag_http_503",
            'Cookie: sid=FirstCanary; {"message": "HTTP_503_SERVICE_UNAVAILABLE", "status": "CARD_EXPIRED"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "HTTP_503_SERVICE_UNAVAILABLE", "status": "CARD_EXPIRED"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "json_diag_http_429",
            'Cookie: sid=FirstCanary; {"message": "HTTP_429_TOO_MANY_REQUESTS", "status": "CARD_EXPIRED"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "HTTP_429_TOO_MANY_REQUESTS", "status": "CARD_EXPIRED"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "json_diag_deadlock_detected",
            'Cookie: sid=FirstCanary; {"message": "DEADLOCK_DETECTED", "status": "CARD_EXPIRED"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "DEADLOCK_DETECTED", "status": "CARD_EXPIRED"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "json_diag_cert_authority_invalid",
            'Cookie: sid=FirstCanary; {"message": "ERR_CERT_AUTHORITY_INVALID", "status": "CARD_EXPIRED"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "ERR_CERT_AUTHORITY_INVALID", "status": "CARD_EXPIRED"}; [REDACTED]',
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "unquoted_note_colon_secret",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, note: mysecretval}; other=SecondCanary",
            None,
            ("FirstCanary", "mysecretval", "SecondCanary"),
            (),
        ),
        (
            "unquoted_code_digits",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, code 1234}; other=SecondCanary",
            None,
            ("FirstCanary", "1234", "SecondCanary"),
            (),
        ),
        (
            "json_diag_pin_digits",
            'Cookie: sid=FirstCanary; {"message": "pin 1234", "status": "CARD_EXPIRED"}; other=SecondCanary',
            None,
            ("FirstCanary", "1234", "SecondCanary"),
            (),
        ),
        (
            "json_diag_card_expired_pin",
            'Cookie: sid=FirstCanary; {"message": "CARD_EXPIRED pin 1234"}; other=SecondCanary',
            None,
            ("FirstCanary", "1234", "SecondCanary"),
            (),
        ),
        (
            "json_diag_card_expired_otp",
            'Cookie: sid=FirstCanary; {"message": "CARD_EXPIRED otp mysecret"}; other=SecondCanary',
            None,
            ("FirstCanary", "mysecret", "SecondCanary"),
            (),
        ),
        (
            "unquoted_bad_secret",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, bad mysecret}; other=SecondCanary",
            None,
            ("FirstCanary", "mysecret", "SecondCanary"),
            (),
        ),
        (
            "unquoted_details_digits",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, details 1234}; other=SecondCanary",
            None,
            ("FirstCanary", "1234", "SecondCanary"),
            (),
        ),
        (
            "paren_err_secret",
            "Cookie: sid=FirstCanary; (CARD_EXPIRED; err mysecretval); sid2=SecondCanary",
            None,
            ("FirstCanary", "mysecretval", "SecondCanary"),
            (),
        ),
        (
            "unquoted_bare_secret_word",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, huntertwo}; other=SecondCanary",
            None,
            ("FirstCanary", "huntertwo", "SecondCanary"),
            (),
        ),
        (
            "unquoted_password_is_secret",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, password is huntertwo}; other=SecondCanary",
            None,
            ("FirstCanary", "huntertwo", "SecondCanary"),
            ("CARD_EXPIRED",),
        ),
        (
            "unquoted_pin_is_digits",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, pin is 123}; other=SecondCanary",
            None,
            ("FirstCanary", "123", "SecondCanary"),
            (),
        ),
        (
            "preserved_paren_note_digits",
            "Cookie: sid=FirstCanary; (note 3999); other=SecondCanary",
            "Cookie: [REDACTED]; (note 3999); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("(note 3999)",),
        ),
        (
            "preserved_retry_in_year",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, retry in 2026}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, retry in 2026}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "preserved_password_is_redacted",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, password is [REDACTED]}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, password is [REDACTED]}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "preserved_secret_kv_redacted",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, secret=LeakMe}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, secret=[REDACTED]}; [REDACTED]",
            ("FirstCanary", "LeakMe", "SecondCanary"),
            (),
        ),
        (
            "preserved_bracket_note_retry",
            "Cookie: sid=FirstCanary; [note: retry]; other=SecondCanary",
            "Cookie: [REDACTED]; [note: retry]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "preserved_bracket_note_see_docs",
            "Cookie: sid=FirstCanary; [note: see docs]; other=SecondCanary",
            "Cookie: [REDACTED]; [note: see docs]; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "preserved_token_validation_failed",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, token validation failed}; other=SecondCanary",
            "Cookie: [REDACTED]; {CARD_EXPIRED, token validation failed}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
        ),
        (
            "preserved_paren_query_url",
            "Cookie: sid=FirstCanary; (https://example.com/ok?lang=en&tab=info); other=SecondCanary",
            "Cookie: [REDACTED]; (https://example.com/ok?lang=en&tab=info); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("https://example.com/ok?lang=en&tab=info",),
        ),
    )

    modes = (
        ("raw", lambda text: text, False),
        (
            "small_json",
            lambda text: json.dumps({"status": "CARD_EXPIRED", "msg": text}),
            True,
        ),
        (
            "585k_json",
            lambda text: json.dumps(
                {"status": "CARD_EXPIRED", "pad": pad_585k, "msg": text}
            ),
            True,
        ),
        (
            "post2048_json",
            lambda text: json.dumps(
                {"status": "CARD_EXPIRED", "items": pad_2048, "msg": text}
            ),
            True,
        ),
    )

    for (
        label,
        raw_text,
        expected_exact,
        forbidden_tokens,
        required_tokens,
    ) in matrix_cases:
      for mode_name, build_payload, is_json in modes:
        with self.subTest(case=label, mode=mode_name):
          payload = build_payload(raw_text)
          out = scrub_sensitive_text(payload)
          decoded = json.loads(out)["msg"] if is_json else out
          for tok in forbidden_tokens:
            self.assertNotIn(tok, out)
            self.assertNotIn(tok, decoded)
          for tok in required_tokens:
            self.assertIn(tok, decoded)
          if expected_exact is not None:
            self.assertEqual(decoded, expected_exact)

    dup_key_cases = (
        (
            "literal_hash_11",
            '{"msg": "see CARD_EXPIRED", "msg#11": "retry now"}',
        ),
        (
            "actual_11_way_duplicate",
            '{"msg": "CARD_EXPIRED",'
            + ",".join(f'"msg": "note {i}"' for i in range(2, 11))
            + ',"msg": "retry now"}',
        ),
    )
    for label, raw_json in dup_key_cases:
      with self.subTest(dup_key=label, mode="raw"):
        raw_out = scrub_sensitive_text(raw_json)
        self.assertIn("retry now", raw_out)
        self.assertIn("CARD_EXPIRED", raw_out)
        self.assertNotIn("[REDACTED]", raw_out)
      with self.subTest(dup_key=label, mode="wrapped"):
        wrapped_out = scrub_sensitive_text(json.dumps({"wrap": raw_json}))
        decoded_wrap = json.loads(wrapped_out)["wrap"]
        self.assertIn("retry now", decoded_wrap)
        self.assertIn("CARD_EXPIRED", decoded_wrap)
        self.assertNotIn("[REDACTED]", decoded_wrap)

    for cv_name in cv_names:
      self.assertIsNone(getattr(te_mod, cv_name).get(), cv_name)

  def test_scrubber_cookie_local_edq_query_urls_errno_and_standalone_allowlist(
      self,
  ):
    import contextvars
    import json

    from analytics import trajectory_extractor as te_mod

    scrub_sensitive_text = te_mod.scrub_sensitive_text
    budget_prefix = ("a={; " * 7) + ("pad=" + ("x" * 2500) + "; ")
    cases = [
        (
            "escaped_quote_json_secret_in_braces",
            (
                r"Cookie: sid=FirstCanary; {\"a\": \"}\","
                r" \"sid\": \"SecretCanary\"}; other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_json_after_budget_prefix",
            (
                "Cookie: "
                + budget_prefix
                + r"{\"a\": \"}\", \"sid\": \"SecretCanary\"};"
                r" other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("SecretCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_brace_diagnostic_and_secret",
            (
                r"Cookie: sid=FirstCanary; {CARD_EXPIRED, \"note\": \"}\";"
                r" auth=SecretCanary}; other=SecondCanary"
            ),
            (
                r"Cookie: [REDACTED]; {CARD_EXPIRED, \"note\": \"}\";"
                r" auth=[REDACTED]}; [REDACTED]"
            ),
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "escaped_quote_paren_diagnostic",
            (
                r"Cookie: sid=FirstCanary; (CARD_EXPIRED, \"note\": \")\");"
                r" other=SecondCanary"
            ),
            r"Cookie: [REDACTED]; (CARD_EXPIRED, \"note\": \")\"); [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "non_json_literal_edq_bracket_control",
            (
                'Cookie: sid=FirstCanary; [see 5\\" CARD_EXPIRED;'
                ' token="Leak1"]; p2=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "non_json_literal_edq_brace_control",
            (
                'Cookie: sid=FirstCanary; {err: \\"CARD_EXPIRED\\",'
                ' sid: "Leak1"}; p2=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "Leak1", "SecondCanary"),
            (),
            False,
        ),
        (
            "non_json_literal_edq_tail_control",
            (
                '(Cookie: (foo; sid=FirstCanary); p1=a\\"b; p2=SecondCanary);'
                ' tail=x\\"'
            ),
            '(Cookie: [REDACTED]; [REDACTED]); tail=x\\"',
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "semicolon_tail_paren_balance",
            (
                "RuntimeError(Cookie: sid=FirstCanary;"
                " (CARD_EXPIRED; note=bad) tail; other=SecondCanary\n)"
            ),
            (
                "RuntimeError(Cookie: [REDACTED];"
                " (CARD_EXPIRED; note=bad) tail; other=SecondCanary\n)"
            ),
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "semicolon_tail_brace_balance",
            (
                "RuntimeError(Cookie: sid=FirstCanary;"
                " {CARD_EXPIRED; note=bad} tail; other=SecondCanary\n)"
            ),
            (
                "RuntimeError(Cookie: [REDACTED];"
                " {CARD_EXPIRED; note=bad} tail; other=SecondCanary\n)"
            ),
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "semicolon_tail_comma_paren_secret",
            (
                "RuntimeError(Cookie: a=1, b=(x=1;y=2) tail;"
                " other=SecondCanary\n)"
            ),
            "RuntimeError(Cookie: [REDACTED] tail; other=SecondCanary\n)",
            ("x=1",),
            (),
            False,
        ),
        (
            "query_url_single_safe_param",
            (
                "(Cookie: sid=FirstCanary;"
                " (https://example.com/status?msg=CARD_EXPIRED);"
                " other=SecondCanary"
            ),
            (
                "(Cookie: [REDACTED];"
                " (https://example.com/status?msg=CARD_EXPIRED); [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "query_url_multi_safe_params",
            (
                "Cookie: sid=FirstCanary;"
                " (https://example.com/status?msg=CARD_EXPIRED&code=503);"
                " other=SecondCanary"
            ),
            (
                "Cookie: [REDACTED];"
                " (https://example.com/status?msg=CARD_EXPIRED&code=503);"
                " [REDACTED]"
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "query_url_secret_token_guard",
            (
                "Cookie: sid=FirstCanary;"
                " (https://example.com/status?token=SecretCanary"
                "&status=CARD_EXPIRED); other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "query_url_unsafe_value_guard",
            (
                "Cookie: sid=FirstCanary;"
                " (https://example.com/ok?msg=MyPass1); other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "MyPass1", "SecondCanary"),
            (),
            False,
        ),
        (
            "errno_json_etimedout_preserve",
            (
                'Cookie: sid=FirstCanary; {"message": "ETIMEDOUT",'
                ' "status": "CARD_EXPIRED"}; other=SecondCanary'
            ),
            (
                'Cookie: [REDACTED]; {"message": "ETIMEDOUT",'
                ' "status": "CARD_EXPIRED"}; [REDACTED]'
            ),
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "diagnostic_retry_year_preserve",
            (
                "Cookie: sid=FirstCanary; {CARD_EXPIRED, retry in 2026};"
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]; {CARD_EXPIRED, retry in 2026}; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "json_dup_prose_control",
            (
                'Cookie: sid=FirstSecret, {"msg": "plain note",'
                ' "msg": "plain two"}'
            ),
            None,
            ("FirstSecret",),
            ("plain note", "plain two"),
            False,
        ),
    ]

    errno_codes = (
        "ECONNREFUSED",
        "ECONNRESET",
        "ENOTFOUND",
        "EAI_AGAIN",
        "EPIPE",
        "DNS_PROBE_FINISHED_NXDOMAIN",
    )
    for code in errno_codes:
      cases.append(
          (
              f"errno_dns_preserve_{code.lower()}",
              (
                  f"Cookie: sid=FirstCanary; {{CARD_EXPIRED, {code}}};"
                  " other=SecondCanary"
              ),
              f"Cookie: [REDACTED]; {{CARD_EXPIRED, {code}}}; [REDACTED]",
              ("FirstCanary", "SecondCanary"),
              (),
              False,
          )
      )

    standalone_secrets = (
        "1234",
        "MyPass1",
        "SecRetX",
        "mypass1",
        "PASS",
        "deadbee",
        "p123",
        "v999",
        "42",
        "xy",
        "pw",
        "tok",
        "30s",
    )
    for sec in standalone_secrets:
      cases.append(
          (
              f"standalone_secret_reject_{sec}",
              (
                  f"Cookie: sid=FirstCanary; {{CARD_EXPIRED, {sec}}};"
                  " other=SecondCanary"
              ),
              "Cookie: [REDACTED]",
              ("FirstCanary", sec, "SecondCanary"),
              (),
              False,
          )
      )

    self._assert_cookie_four_mode_matrix(cases)

    nested_inner = (
        r"Cookie: sid=FirstCanary; {CARD_EXPIRED, \"note\": \"unclosed;"
        r" auth=SecretCanary}; other=SecondCanary"
    )
    nested_cookie = nested_inner
    nested_json = nested_inner
    for idx in range(10):
      nested_cookie = (
          f"Cookie: wrap_{idx}=Leak{idx}; {{CARD_EXPIRED, {nested_cookie}}}"
      )
      nested_json = json.dumps(
          {
              f"w{idx}": (
                  f"Cookie: wrap_{idx}=Leak{idx}; {{CARD_EXPIRED, {nested_json}}}"
              ),
          }
      )
    nested_cases = (
        (
            "nested_cookie_depth_10_json_wrapper",
            json.dumps({"msg": nested_cookie}),
        ),
        ("nested_json_cookie_wrapper_depth_10", nested_json),
    )
    for case_name, payload in nested_cases:
      with self.subTest(nested_cookie_depth=case_name):
        out = scrub_sensitive_text(payload)
        self.assertIn("[REDACTED]", out)
        for token in ("FirstCanary", "SecretCanary", "SecondCanary"):
          self.assertNotIn(token, out)
        for idx in range(10):
          self.assertNotIn(f"Leak{idx}", out)

    scaling_cases = (
        (
            "local_edq_unclosed_braces_2000",
            "Cookie: " + (r"{\"a\": " * 2000) + "sid=FirstCanary",
        ),
        (
            "local_edq_closed_braces_500",
            "Cookie: " + (r"a={\"k\":\"}\"}; " * 500) + "sid=FirstCanary",
        ),
    )
    for case_name, payload in scaling_cases:
      with self.subTest(cookie_scaling=case_name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertNotIn("FirstCanary", out)
        self.assertIn("[REDACTED]", out)
        self.assertLess(elapsed, 2.5)

    scrubber_cvars = [
        (name, obj)
        for name, obj in vars(te_mod).items()
        if isinstance(obj, contextvars.ContextVar)
    ]
    self.assertEqual(len(scrubber_cvars), 5)
    for cvar_name, cvar in scrubber_cvars:
      with self.subTest(context_var=cvar_name):
        self.assertIsNone(cvar.get())

  def test_scrubber_cookie_mid_header_diagnostics_nameless_and_chain_context(
      self,
  ):
    cases = [
        # Mid-header preserved diagnostics across separator variations.
        (
            "mid_diag_upper_code_semi_space",
            "Cookie: sid=FirstCanary; CARD_EXPIRED; other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "CARD_EXPIRED"),
            True,
        ),
        (
            "mid_diag_lower_phrase_comma_space",
            "Cookie: sid=FirstCanary, card expired, other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "card expired"),
            True,
        ),
        (
            "mid_diag_retry_later_tight_semi",
            "Cookie: sid=FirstCanary;retry later;other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "retry later"),
            False,
        ),
        (
            "mid_diag_token_expired_mixed_sep",
            "Cookie: sid=FirstCanary; Token expired, other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "Token expired"),
            False,
        ),
        (
            "mid_diag_http_401",
            "Cookie: sid=FirstCanary; HTTP 401; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "HTTP 401"),
            False,
        ),
        (
            "mid_diag_401_unauthorized_comma",
            "Cookie: sid=FirstCanary, 401 Unauthorized, other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "401 Unauthorized"),
            False,
        ),
        (
            "mid_diag_token_validation_failed",
            "Cookie: sid=FirstCanary; token validation failed;"
            " other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "token validation failed"),
            False,
        ),
        (
            "mid_diag_auth_failed_tight_semi",
            "Cookie: sid=FirstCanary;auth failed;other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "auth failed"),
            False,
        ),
        (
            "mid_diag_code_with_paren",
            "Cookie: sid=FirstCanary; CARD_EXPIRED (retry);"
            " other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "CARD_EXPIRED (retry)"),
            False,
        ),
        (
            "mid_diag_status_401_mixed_sep",
            "Cookie: sid=FirstCanary; status: 401, other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "status: 401"),
            False,
        ),
        (
            "mid_diag_note_retry_later",
            "Cookie: sid=FirstCanary; note: retry later; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "note: retry later"),
            False,
        ),
        (
            "mid_diag_permission_denied_caller",
            "Cookie: sid=FirstCanary; PERMISSION_DENIED:"
            " caller lacks access; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "PERMISSION_DENIED: caller lacks access"),
            False,
        ),
        (
            "mid_diag_warning_cookie_too_large",
            "Cookie: sid=FirstCanary, warning: cookie too large,"
            " other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "warning: cookie too large"),
            False,
        ),
        (
            "mid_diag_see_docs_for_info",
            "Cookie: sid=FirstCanary; see docs for info; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]", "see docs for info"),
            False,
        ),
        # Mid-header nameless cookies and empty/eq segments between pairs.
        (
            "mid_nameless_mixed_alnum",
            "Cookie: sid=FirstCanary; Zx9KqPLm2v; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v", "SecondCanary"),
            ("[REDACTED]",),
            True,
        ),
        (
            "mid_nameless_hex_comma",
            "Cookie: sid=FirstCanary, 7f3a9c2e1b, other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "7f3a9c2e1b", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_nameless_alnum_tight_semi",
            "Cookie: sid=FirstCanary;abc123def;other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "abc123def", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_nameless_alpha_word",
            "Cookie: sid=FirstCanary; namelessvalue; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "namelessvalue", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_nameless_camel_case_comma",
            "Cookie: sid=FirstCanary, CardExpired, other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "CardExpired", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_nameless_digits",
            "Cookie: sid=FirstCanary; 12345; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "12345", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_attr_secure_between_pairs",
            "Cookie: sid=FirstCanary; secure; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_attr_httponly_tight_semi",
            "Cookie: sid=FirstCanary;HttpOnly;other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_empty_tight_semi",
            "Cookie: sid=FirstCanary;;other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_empty_spaced_semi",
            "Cookie: sid=FirstCanary; ; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            True,
        ),
        (
            "mid_empty_spaced_comma",
            "Cookie: sid=FirstCanary, , other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_bare_equals",
            "Cookie: sid=FirstCanary; =; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            ("[REDACTED]",),
            False,
        ),
        (
            "mid_equals_value",
            "Cookie: sid=FirstCanary; =SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            ("[REDACTED]",),
            True,
        ),
        # Leading and trailing nameless/opaque values and leading diagnostics.
        (
            "leading_nameless_before_pair",
            "Cookie: namelessvalue; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("namelessvalue", "SecondCanary"),
            ("[REDACTED]",),
            True,
        ),
        (
            "leading_nameless_set_cookie_with_path",
            "Set-Cookie: abc123secret; Path=/",
            "Set-Cookie: [REDACTED]",
            ("abc123secret",),
            ("[REDACTED]",),
            True,
        ),
        (
            "multi_set_cookie_second_nameless",
            "Set-Cookie: sid=FirstCanary; Path=/, namelessSecret; Path=/",
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "namelessSecret"),
            ("[REDACTED]",),
            True,
        ),
        (
            "leading_diag_phrase_before_pair",
            "Cookie: card expired; sessionid=SecondCanary",
            "Cookie: card expired; [REDACTED]",
            ("SecondCanary",),
            ("card expired", "[REDACTED]"),
            True,
        ),
        (
            "leading_diag_status_before_pair",
            "Cookie: status: 401; sessionid=SecondCanary",
            "Cookie: status: 401; [REDACTED]",
            ("SecondCanary",),
            ("status: 401", "[REDACTED]"),
            False,
        ),
        (
            "trailing_nameless_after_lower_diag",
            "Cookie: sid=FirstCanary; card expired; Zx9KqPLm2v",
            "Cookie: [REDACTED]; card expired; [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            ("card expired", "[REDACTED]"),
            True,
        ),
        (
            "trailing_nameless_after_upper_diag",
            "Cookie: sid=FirstCanary; CARD_EXPIRED; Zx9KqPLm2v",
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            ("CARD_EXPIRED", "[REDACTED]"),
            False,
        ),
        # Preserved controls.
        (
            "control_trailing_word_after_nameless",
            "Cookie: sid=FirstCanary; Zx9KqPLm2v; trailing",
            "Cookie: [REDACTED]; trailing",
            ("FirstCanary", "Zx9KqPLm2v"),
            ("[REDACTED]", "trailing"),
            True,
        ),
        (
            "control_set_cookie_quoted_and_flags",
            'Set-Cookie: sid=FirstSecret; "see docs"; CustomFlag; trailing',
            'Set-Cookie: [REDACTED]; "see docs"; CustomFlag; trailing',
            ("FirstSecret",),
            ("[REDACTED]", "see docs", "CustomFlag", "trailing"),
            True,
        ),
        (
            "control_hex_token_equals_rejected",
            "Cookie: c9f8a7b6c5d4 = rejected",
            "Cookie: [REDACTED] = rejected",
            ("c9f8a7b6c5d4",),
            ("[REDACTED] = rejected",),
            False,
        ),
        (
            "control_hex_token_colon_rejected",
            "Cookie: c9f8a7b6c5d4: rejected",
            "Cookie: [REDACTED]: rejected",
            ("c9f8a7b6c5d4",),
            ("[REDACTED]: rejected",),
            False,
        ),
        (
            "control_set_cookie_httponly_and_diag",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            "Set-Cookie: HttpOnly, CARD_EXPIRED",
            (),
            ("Set-Cookie: HttpOnly, CARD_EXPIRED",),
            True,
        ),
    ]
    self._assert_cookie_four_mode_matrix(cases)

  def test_scrubber_cookie_diag_bypass_guards_4digit_context_and_url_query(
      self,
  ):
    cases = []

    reject_mid_cases = (
        # Lowercase/CamelCase/stem container guards.
        (
            "reject_json_error_camel_secret",
            '{"message": "error SecretTokenCanary"}',
            ("SecretTokenCanary",),
            True,
        ),
        (
            "reject_json_error_demo_token",
            '{"message": "error tok_demo_abcdefghi"}',
            ("tok_demo_abcdefghi",),
            False,
        ),
        (
            "reject_bracket_error_camel_secret",
            '["error SecretTokenCanary"]',
            ("SecretTokenCanary",),
            False,
        ),
        (
            "reject_paren_error_demo_token",
            "(error tok_demo_abcdefghi)",
            ("tok_demo_abcdefghi",),
            False,
        ),
        (
            "reject_paren_error_secret_stem",
            "(error mysecretkey)",
            ("mysecretkey",),
            False,
        ),
        (
            "reject_json_failed_camel_secret",
            '{"message": "failed SecretCanaryX"}',
            ("SecretCanaryX",),
            False,
        ),
        (
            "reject_paren_failed_camel_token",
            "(failed myTokenValue)",
            ("myTokenValue",),
            False,
        ),
        # Colon labels, multi-word phrases, sensitive stems, and lead words.
        (
            "reject_brace_note_colon_multiword",
            "{CARD_EXPIRED, note: alpha tokval}",
            ("tokval",),
            False,
        ),
        (
            "reject_brace_code_colon_multiword",
            "{CARD_EXPIRED: alpha tokval}",
            ("tokval",),
            False,
        ),
        (
            "reject_brace_note_multiword",
            "{CARD_EXPIRED, note alpha tokval}",
            ("tokval",),
            False,
        ),
        (
            "reject_bracket_note_check_secret",
            "[note: check xYzSecret9]",
            ("xYzSecret9",),
            False,
        ),
        (
            "reject_bracket_note_alpha_tokval",
            "[note: alpha tokval]",
            ("tokval",),
            False,
        ),
        (
            "reject_paren_warning_pass_secret",
            "(warning: pass xyzSecret)",
            ("xyzSecret",),
            False,
        ),
        (
            "reject_brace_sensitive_stem_authkey",
            "{CARD_EXPIRED, authkey}",
            ("authkey",),
            False,
        ),
        (
            "reject_brace_auth_lead_secret",
            "{CARD_EXPIRED, auth xYzCanary}",
            ("xYzCanary",),
            True,
        ),
        (
            "reject_brace_session_lead_secret",
            "{CARD_EXPIRED, session xYzCanary}",
            ("xYzCanary",),
            False,
        ),
        (
            "reject_brace_auth_token_secret",
            "{CARD_EXPIRED, auth token swordfish}",
            ("swordfish",),
            False,
        ),
        (
            "reject_paren_use_token_stem",
            "(CARD_EXPIRED, use mytokenval)",
            ("mytokenval",),
            False,
        ),
        # Secret 4-digit context.
        (
            "reject_4digit_pin",
            "{CARD_EXPIRED, pin 4821}",
            ("4821",),
            True,
        ),
        (
            "reject_4digit_code",
            "{CARD_EXPIRED, code 4821}",
            ("4821",),
            False,
        ),
        (
            "reject_4digit_details",
            "{CARD_EXPIRED, details 4821}",
            ("4821",),
            False,
        ),
        (
            "reject_4digit_code_is",
            "{CARD_EXPIRED, code is 4821}",
            ("4821",),
            False,
        ),
        (
            "reject_4digit_after",
            "{CARD_EXPIRED, after 4821}",
            ("4821",),
            False,
        ),
        (
            "reject_4digit_otp",
            "(otp 3947)",
            ("3947",),
            True,
        ),
        (
            "reject_4digit_passcode",
            "(the passcode was 7193)",
            ("7193",),
            False,
        ),
        (
            "reject_4digit_bare",
            "(4821)",
            ("4821",),
            False,
        ),
        (
            "reject_4digit_paren_auth",
            "(auth 8462)",
            ("8462",),
            False,
        ),
        (
            "reject_4digit_brace_auth",
            "{CARD_EXPIRED, auth 2077}",
            ("2077",),
            False,
        ),
        # URL safe query tightening (reject).
        (
            "reject_url_query_tab_secret",
            "(https://example.com/ok?tab=tokvalhere)",
            ("tokvalhere",),
            True,
        ),
        (
            "reject_url_query_page_secret",
            "(https://example.com/ok?page=swordfish)",
            ("swordfish",),
            False,
        ),
    )
    for name, seg, extra_forbidden, inline_585k in reject_mid_cases:
      cases.append(
          (
              name,
              f"Cookie: sid=FirstCanary; {seg}; other=SecondCanary",
              "Cookie: [REDACTED]",
              ("FirstCanary", *extra_forbidden, "SecondCanary"),
              ("[REDACTED]",),
              inline_585k,
          )
      )

    preserve_mid_cases = (
        # Container guards (preserve).
        (
            "preserve_json_token_expired",
            '{"message": "Token expired"}',
            ("Token expired",),
            True,
        ),
        (
            "preserve_paren_http_401",
            "(HTTP 401)",
            ("(HTTP 401)",),
            False,
        ),
        (
            "preserve_paren_401_unauthorized",
            "(401 Unauthorized)",
            ("(401 Unauthorized)",),
            False,
        ),
        # Colon labels and safe phrases (preserve).
        (
            "preserve_paren_cookies_disabled",
            "(CARD_EXPIRED: cookies disabled)",
            ("(CARD_EXPIRED: cookies disabled)",),
            True,
        ),
        (
            "preserve_paren_auth_token_expired",
            "(CARD_EXPIRED, auth token expired)",
            ("(CARD_EXPIRED, auth token expired)",),
            False,
        ),
        (
            "preserve_bracket_note_see_docs",
            "[note: see docs]",
            ("[note: see docs]",),
            False,
        ),
        (
            "preserve_brace_authorization_denied",
            "{PERMISSION_DENIED: authorization denied}",
            ("{PERMISSION_DENIED: authorization denied}",),
            True,
        ),
        # Technical 4-digit context (preserve).
        (
            "preserve_json_port_8080",
            '{"message": "connection refused on port 8080",'
            ' "status": "CARD_EXPIRED"}',
            ("connection refused on port 8080", "CARD_EXPIRED"),
            True,
        ),
        (
            "preserve_json_timeout_1500_ms",
            '{"message": "timed out after 1500 ms",'
            ' "status": "CARD_EXPIRED"}',
            ("timed out after 1500 ms", "CARD_EXPIRED"),
            False,
        ),
        (
            "preserve_brace_port_5432",
            "{CARD_EXPIRED, port 5432}",
            ("{CARD_EXPIRED, port 5432}",),
            False,
        ),
        (
            "preserve_brace_error_1001",
            "{CARD_EXPIRED, error 1001}",
            ("{CARD_EXPIRED, error 1001}",),
            False,
        ),
        (
            "preserve_paren_retry_3000_ms",
            "(CARD_EXPIRED, retry 3000 ms)",
            ("(CARD_EXPIRED, retry 3000 ms)",),
            False,
        ),
        (
            "preserve_brace_latency_1500",
            "{CARD_EXPIRED, latency 1500}",
            ("{CARD_EXPIRED, latency 1500}",),
            False,
        ),
        (
            "preserve_brace_limit_5000_qps",
            "{CARD_EXPIRED, limit 5000 qps}",
            ("{CARD_EXPIRED, limit 5000 qps}",),
            False,
        ),
        (
            "preserve_brace_retry_in_2026",
            "{CARD_EXPIRED, retry in 2026}",
            ("{CARD_EXPIRED, retry in 2026}",),
            True,
        ),
        (
            "preserve_paren_note_3999",
            "(note 3999)",
            ("(note 3999)",),
            False,
        ),
        # URL safe query tightening (preserve).
        (
            "preserve_url_query_lang_tab",
            "(https://example.com/ok?lang=en&tab=info)",
            ("(https://example.com/ok?lang=en&tab=info)",),
            True,
        ),
        (
            "preserve_url_query_hl_page",
            "(https://example.com/ok?hl=es-419&page=overview)",
            ("(https://example.com/ok?hl=es-419&page=overview)",),
            False,
        ),
        (
            "preserve_url_query_lang_version",
            "(https://example.com/ok?lang=en_US&v=1.2.3)",
            ("(https://example.com/ok?lang=en_US&v=1.2.3)",),
            False,
        ),
    )
    for name, seg, required_parts, inline_585k in preserve_mid_cases:
      cases.append(
          (
              name,
              f"Cookie: sid=FirstCanary; {seg}; other=SecondCanary",
              f"Cookie: [REDACTED]; {seg}; [REDACTED]",
              ("FirstCanary", "SecondCanary"),
              ("[REDACTED]", *required_parts),
              inline_585k,
          )
      )

    cases.extend(
        [
            (
                "reject_json_status_error_secret_stem",
                'Cookie: sid=FirstCanary; {"status": "CARD_EXPIRED",'
                ' "message": "error mysecretkey"}; other=SecondCanary',
                'Cookie: [REDACTED]; {"status": "CARD_EXPIRED",'
                ' "message": "[REDACTED]"}; [REDACTED]',
                ("FirstCanary", "mysecretkey", "SecondCanary"),
                ("[REDACTED]", "CARD_EXPIRED"),
                True,
            ),
            (
                "reject_json_card_expired_note_tokval",
                "Cookie: sid=FirstCanary;"
                ' {"message": "CARD_EXPIRED, note: tokval"}; other=SecondCanary',
                'Cookie: [REDACTED]; {"message": "[REDACTED]"}; [REDACTED]',
                ("FirstCanary", "tokval", "SecondCanary"),
                ("[REDACTED]",),
                True,
            ),
            (
                "reject_json_note_card_expired_tokval",
                'Cookie: sid=FirstCanary; {"note": "CARD_EXPIRED tokval"};'
                " other=SecondCanary",
                'Cookie: [REDACTED]; {"note": "[REDACTED]"}; [REDACTED]',
                ("FirstCanary", "tokval", "SecondCanary"),
                ("[REDACTED]",),
                False,
            ),
            (
                "preserve_brace_auth_kv_redacted",
                "Cookie: sid=FirstCanary;"
                " {CARD_EXPIRED, authorization=SecretCanary}; other=SecondCanary",
                "Cookie: [REDACTED];"
                " {CARD_EXPIRED, authorization=[REDACTED]}; [REDACTED]",
                ("FirstCanary", "SecretCanary", "SecondCanary"),
                ("[REDACTED]", "CARD_EXPIRED", "authorization=[REDACTED]"),
                True,
            ),
        ]
    )
    self._assert_cookie_four_mode_matrix(cases)

  def test_scrubber_cookie_linear_edq_memo_and_mid_chain_scaling(self):
    import contextvars  # noqa: PLC0415

    from analytics import trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_sensitive_text = te_mod.scrub_sensitive_text
    pad_2048 = "p" * 2200
    pad_585k = "p" * 585_000

    lead_units = (
        ("quote_lead", 'Cookie: "FirstCanary" ok '),
        ("paren_lead", "Cookie: (FirstCanary) ok "),
        ("bracket_lead", "Cookie: [FirstCanary] ok "),
        ("brace_lead", "Cookie: {FirstCanary} ok "),
    )
    for lead_name, unit in lead_units:
      raw_dump = (unit * 2000) + r"\"x\""
      json_body_2k = (unit * 2000) + '"x"'
      json_body_1k = (unit * 1000) + '"x"'
      mode_cases = (
          ("raw", raw_dump, 2.5),
          ("small_json", json.dumps({"msg": json_body_2k}), 2.5),
          (
              "post2048_json",
              json.dumps({"pad": pad_2048, "msg": json_body_2k}),
              2.5,
          ),
          (
              "585k_json",
              json.dumps({"pad": pad_585k, "msg": json_body_1k}),
              2.0,
          ),
      )
      for mode_name, payload, max_sec in mode_cases:
        with self.subTest(edq_memo=f"{lead_name}_{mode_name}"):
          out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
          self.assertLess(elapsed, max_sec)
          self.assertNotIn("FirstCanary", out)
          self.assertIn("[REDACTED]", out)
          self.assertIn(r"\"x\"", out)

    chain_stress_cases = (
        (
            "bracket_lead_escaped_quote_chain",
            "Cookie: [0]; " + r"[a=\"1]; " * 2000,
            ("[0]",),
        ),
        (
            "quote_lead_escaped_quote_chain",
            'Cookie: "tok1", ' + r"[a=\"1], " * 2000,
            ("tok1",),
        ),
        (
            "paren_lead_escaped_quote_chain",
            "Cookie: (tok1); " + r"[a=\"1]; " * 2000,
            ("tok1",),
        ),
        (
            "bracket_lead_diag_escaped_quote_chain",
            "Cookie: [0]; " + r"{CARD_EXPIRED, a=\"1}; " * 2000,
            ("[0]",),
        ),
    )
    for case_name, payload, forbidden in chain_stress_cases:
      with self.subTest(chain_edq_stress=case_name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 2.5)
        self.assertIn("[REDACTED]", out)
        for token in forbidden:
          self.assertNotIn(token, out)

    mid_chain_cases = (
        (
            "mid_chain_prose_4000",
            "Cookie: sid=a" + ("; word1 word2" * 4000) + "; tail prose",
            ("word1 word2", "tail prose"),
        ),
        (
            "mid_chain_diag_4000",
            "Cookie: sid=a" + ("; retry later" * 4000) + "; tail prose",
            ("retry later", "tail prose"),
        ),
    )
    for case_name, payload, preserved in mid_chain_cases:
      with self.subTest(mid_chain_scaling=case_name):
        out, elapsed = _timed_scrub_median_sec(scrub_sensitive_text, payload)
        self.assertLess(elapsed, 2.5)
        self.assertIn("[REDACTED]", out)
        self.assertNotIn("sid=a", out)
        for text in preserved:
          self.assertIn(text, out)

    multi_hdr_shapes = (
        ("paren_see_docs", lambda k: "Cookie: (a) see docs " * k),
        ("brace_see_docs", lambda k: "Cookie: {a} see docs " * k),
        (
            "req_none_sent",
            lambda k: " ".join(
                f"req{i} Cookie: (none) sent;" for i in range(k)
            ),
        ),
        (
            "req_theme_dark",
            lambda k: " ".join(f"req{i} Cookie: theme=dark;" for i in range(k)),
        ),
        (
            "req_paren_theme_dark",
            lambda k: " ".join(
                f"req{i} Cookie: (sess) theme=dark;" for i in range(k)
            ),
        ),
        (
            "req_a1_card_expired",
            lambda k: " ".join(
                f"req{i} Cookie: a=1; CARD_EXPIRED;" for i in range(k)
            ),
        ),
        (
            "req_a1_x_see_docs",
            lambda k: " ".join(
                f"req{i} Cookie: a=1; (x) see docs;" for i in range(k)
            ),
        ),
        ("bracket_mid_docs", lambda k: "Cookie: a=1; [x] see docs " * k),
        ("quote_mid_docs", lambda k: 'Cookie: a=1; "q" see docs ' * k),
        (
            "req_ws_eq",
            lambda k: " ".join(f"req{i} Cookie: sid = X;" for i in range(k)),
        ),
        (
            "paren_with_semi_eq_tail",
            lambda k: ("Cookie: (FirstCanary); ok " * k) + r"\"x\"",
        ),
        (
            "bracket_with_semi_eq_tail",
            lambda k: ("Cookie: [FirstCanary]; ok " * k) + r"\"x\"",
        ),
    )
    for shape_name, gen_fn in multi_hdr_shapes:
      with self.subTest(multi_hdr_linear=shape_name):
        s_1k = gen_fn(1000)
        s_2k = gen_fn(2000)
        _, dt_1k = _timed_scrub_median_sec(scrub_sensitive_text, s_1k)
        _, dt_2k = _timed_scrub_median_sec(scrub_sensitive_text, s_2k)
        self.assertLess(dt_2k, 2.5)
        self.assertLess(dt_2k / max(dt_1k, 0.01), 3.0)

    scrubber_cvars = [
        (name, obj)
        for name, obj in vars(te_mod).items()
        if isinstance(obj, contextvars.ContextVar)
    ]
    self.assertEqual(len(scrubber_cvars), 5)
    for cvar_name, cvar in scrubber_cvars:
      with self.subTest(context_var=cvar_name):
        self.assertIsNone(cvar.get())

  def test_cookie_header_fail_closed_mid_whitespace_eq_containers_and_edq_memo(
      self,
  ) -> None:
    import concurrent.futures  # noqa: PLC0415
    import contextvars  # noqa: PLC0415
    import random  # noqa: PLC0415
    import statistics  # noqa: PLC0415
    import time  # noqa: PLC0415

    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    jwt_tok = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiJ1c2VyMSJ9."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    bare_diags = (
        "port 8080",
        "1500 ms",
        "error 1001",
        "timeout 5000 ms",
        "timeout 1500 ms",
        "latency 1500 ms",
        "retry in 2500 ms",
        "retry in 2026",
        "retry after 30s",
        "DEADLINE_EXCEEDED after 30s",
        "ERR_TOO_MANY_REDIRECTS",
        "TLS 1.2 required",
        "attempt 3 of 5",
        "card expired 2024",
        "expired 2024",
        "valid through 2025",
        "copyright 2024",
        "since 2019",
        "deprecated since 2019",
        "in 2024",
        "until 2030",
        "max 4096 bytes",
        "limit 1000",
        "line 1234",
        "user's session expired",
        "region us-central1",
        "SameSite=Lax enforced",
    )
    paren_diags = (
        "(card expired 2024)",
        "(expired 2024)",
        "(valid through 2025)",
        "(copyright 2024)",
        "(retry after 30s)",
        "(DEADLINE_EXCEEDED after 30s)",
        "(ERR_TOO_MANY_REDIRECTS)",
        "(SameSite=Lax enforced)",
        "(it's expired)",
        "(user's session expired)",
        "(user's token isn't valid)",
        "(don't retry)",
        "(region us-central1)",
        "(timeout 5000 ms)",
        "(port 8080)",
        "(line 1234)",
    )
    snake_eol_tokens = (
        "auth_tok",
        "secret_token",
        "jwt_token",
        "api_key",
        "session_id",
        "bearer_tok",
        "password_val",
        "mysecretval",
        "a_b",
    )

    cases: list[
        tuple[str, str, str | None, tuple[str, ...], tuple[str, ...], bool]
    ] = [
        (
            "nameless_130hex_mid",
            "Cookie: _ga=GA1.2.3; " + ("c3" * 65) + "; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("c3" * 65, "SecondCanary"),
            (),
            True,
        ),
        (
            "nameless_200hex_mid",
            "Cookie: _ga=GA1.2.3; " + ("d4" * 100) + "; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("d4" * 100, "SecondCanary"),
            (),
            False,
        ),
        (
            "nameless_300hex_mid",
            "Cookie: _ga=GA1.2.3; " + ("e5" * 150) + "; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("e5" * 150, "SecondCanary"),
            (),
            False,
        ),
        (
            "nameless_jwt_mid",
            f"Cookie: _ga=GA1.2.3; {jwt_tok}; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV", "SecondCanary"),
            (),
            True,
        ),
        (
            "long_prose_mid",
            "Cookie: sid=FirstCanary; "
            + ("retry later " * 25)
            + "; sessionid=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "long_word_300_mid",
            "Cookie: sid=FirstCanary; "
            + ("x" * 300)
            + "; sessionid=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "x" * 50, "SecondCanary"),
            (),
            False,
        ),
        (
            "opaque_134_mid",
            "Cookie: sid=FirstCanary; "
            + ("Q" * 64)
            + ("z" * 70)
            + "; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "Q" * 10, "SecondCanary"),
            (),
            False,
        ),
        (
            "url_bare_mid",
            "Cookie: sid=FirstCanary; see https://example.com/help; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "url_paren_mid",
            "Cookie: sid=FirstCanary; see (https://example.com/help); other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "url_details_mid",
            "Cookie: sid=FirstCanary; details: https://example.com/err/42; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "url_lang_secret_mid",
            "Cookie: sid=FirstCanary; see (https://example.com/help?lang=en-Zx9K); other=SecondCanary",
            None,
            ("FirstCanary", "Zx9K", "SecondCanary"),
            (),
            False,
        ),
        (
            "req_id_hex_mid",
            "Cookie: sid=FirstCanary; request id 7f3a9c2e; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "user_alice_mid",
            "Cookie: sid=FirstCanary; user alice; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "key_rotated_mid",
            "Cookie: sid=FirstCanary; key rotated; other=SecondCanary",
            None,
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "trace_hex_mid",
            "Cookie: sid=FirstCanary; trace 4bf92f3577b34da6a3ce929d0e0e4736; other=SecondCanary",
            None,
            ("FirstCanary", "4bf92f35", "SecondCanary"),
            (),
            False,
        ),
        (
            "eol_trailing_word_kept",
            'Cookie: sid=FirstCanary; "SecondCanary"; trailing_word',
            "Cookie: [REDACTED]; trailing_word",
            ("FirstCanary", "SecondCanary"),
            ("trailing_word",),
            True,
        ),
        (
            "eol_nice_day_kept",
            "Cookie: sid=FirstCanary; have a nice day",
            "Cookie: [REDACTED]; have a nice day",
            ("FirstCanary",),
            ("have a nice day",),
            False,
        ),
        (
            "eol_see_docs_kept",
            "Cookie: sid=FirstCanary; (see docs)",
            "Cookie: [REDACTED]; (see docs)",
            ("FirstCanary",),
            ("(see docs)",),
            False,
        ),
        (
            "standalone_30s_rejected",
            "Cookie: sid=FirstCanary; {CARD_EXPIRED, 30s}; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "30s", "SecondCanary"),
            (),
            True,
        ),
        (
            "ws_eq_mid_semi",
            "Cookie: sid=FirstCanary; = SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "ws_eq_eol",
            "Cookie: sid=FirstCanary; = SecondVal",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal"),
            (),
            False,
        ),
        (
            "ws_eq_lead",
            "Cookie: = SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "bare_eq_lead",
            "Cookie: =; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("SecondCanary",),
            (),
            False,
        ),
        (
            "set_cookie_ws_eq",
            "Set-Cookie: sid=FirstCanary; = SecondVal; Path=/",
            "Set-Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal"),
            (),
            True,
        ),
        (
            "ws_eq_with_diag_mid",
            "Cookie: sid=FirstCanary; = SecretCanary; CARD_EXPIRED; other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            False,
        ),
        (
            "key_eq_sp_rhs",
            "Cookie: sid=FirstCanary; key= SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "key_sp_eq_sp_rhs",
            "Cookie: sid=FirstCanary; key = SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            False,
        ),
        (
            "key_tab_eq_tab_rhs",
            "Cookie: sid=FirstCanary; key\t=\tSecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            False,
        ),
        (
            "lead_key_sp_eq_sp_rhs",
            "Cookie: key = SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "lead_samesite_enforced",
            "Cookie: SameSite=Lax enforced; other=SecondCanary",
            "Cookie: SameSite=Lax enforced; [REDACTED]",
            ("SecondCanary",),
            ("SameSite=Lax enforced",),
            True,
        ),
        (
            "rejected_pin_nonreg",
            "Cookie: c9f8a7b6c5d4 = rejected",
            "Cookie: [REDACTED] = rejected",
            ("c9f8a7b6c5d4",),
            ("= rejected",),
            True,
        ),
        (
            "eol_err_redirects_kept",
            "Cookie: sid=FirstCanary; ERR_TOO_MANY_REDIRECTS",
            "Cookie: [REDACTED]; ERR_TOO_MANY_REDIRECTS",
            ("FirstCanary",),
            ("ERR_TOO_MANY_REDIRECTS",),
            False,
        ),
        (
            "eol_http_401_kept",
            "Cookie: sid=FirstCanary; HTTP_401",
            "Cookie: [REDACTED]; HTTP_401",
            ("FirstCanary",),
            ("HTTP_401",),
            False,
        ),
        (
            "eol_tls_1_2_kept",
            "Cookie: sid=FirstCanary; TLS_1_2",
            "Cookie: [REDACTED]; TLS_1_2",
            ("FirstCanary",),
            ("TLS_1_2",),
            False,
        ),
        (
            "adj_empty_braces_flush",
            "Cookie: sid=FirstCanary; {}{}other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "adj_json_secrets",
            'Cookie: sid=FirstCanary; {"a":"SecretA"}{"b":"SecretB"}; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecretB", "SecondCanary"),
            (),
            True,
        ),
        (
            "adj_brackets",
            "Cookie: sid=FirstCanary; [1][2]; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "adj_parens",
            "Cookie: sid=FirstCanary; (a)(b); other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "space_separated_parens_bad",
            "Cookie: sid=FirstCanary; (ok) (bad=SecretB); other=SecondCanary",
            "Cookie: [REDACTED]; (ok) [REDACTED]",
            ("FirstCanary", "SecretB", "SecondCanary"),
            ("(ok)",),
            True,
        ),
        (
            "adj_msg_then_token_json",
            'Cookie: sid=FirstCanary; {"message": "Token expired"}{"token": "SecretB"}; other=SecondCanary',
            'Cookie: [REDACTED]; {"message": "Token expired"}[REDACTED]',
            ("FirstCanary", "SecretB", "SecondCanary"),
            ('"Token expired"',),
            True,
        ),
        (
            "lead_adj_braces",
            "Cookie: {}{}; other=SecondCanary",
            "Cookie: [REDACTED]; [REDACTED]",
            ("SecondCanary",),
            (),
            True,
        ),
        (
            "paren_followed_by_pair",
            "Cookie: sid=FirstCanary; (x) other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "mid_then_paren_then_pair",
            "Cookie: sid=FirstCanary; abc; (x) other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "card_expired_paren_tail_nonreg",
            "Cookie: sid=FirstCanary; (CARD_EXPIRED) tail",
            "Cookie: [REDACTED]; (CARD_EXPIRED) tail",
            ("FirstCanary",),
            ("(CARD_EXPIRED) tail",),
            True,
        ),
        (
            "runtime_cookie_tail_nonreg",
            "RuntimeError(Cookie: a=1, b=(x=1; y=2) tail; other=SecondCanary\n)",
            "RuntimeError(Cookie: [REDACTED] tail; other=SecondCanary\n)",
            ("=1",),
            ("tail; other=SecondCanary",),
            False,
        ),
        (
            "nested_cookie_hdr_split",
            "Cookie: s0=Secret0; Cookie: s1=Secret1; other=Secret2",
            "Cookie: [REDACTED]; Cookie: [REDACTED]",
            ("Secret0", "Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "lead_sid_ws_eq_single",
            "Cookie: sid = FirstCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "lead_phpsessid_ws_eq",
            "Cookie: PHPSESSID = r2t5uvjq435r4q7ib3vtdjq120",
            "Cookie: [REDACTED]",
            ("r2t5uvjq435r4q7ib3vtdjq120",),
            (),
            True,
        ),
        (
            "lead_session_id_ws_eq_hex",
            "Cookie: session_id = 9f8a7b6c5d4e3f2a1b0c",
            "Cookie: [REDACTED]",
            ("9f8a7b6c5d4e3f2a1b0c",),
            (),
            False,
        ),
        (
            "lead_sid_ws_eq_short_alnum",
            "Cookie: sid = abc123",
            "Cookie: [REDACTED]",
            ("abc123",),
            (),
            False,
        ),
        (
            "lead_sid_ws_eq_quoted",
            'Cookie: sid = "FirstCanary"',
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "lead_lower_jsessionid_ws_eq",
            "cookie: JSESSIONID = FirstCanary",
            "cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            False,
        ),
        (
            "lead_both_ws_eq_pairs",
            "Cookie: sid = FirstCanary; other = SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "http_req_lead_ws_eq_and_theme",
            "GET / HTTP/1.1\r\n"
            "Cookie: sid = FirstCanary; theme = dark\r\nHost: x",
            "GET / HTTP/1.1\r\nCookie: [REDACTED]\r\nHost: x",
            ("FirstCanary",),
            ("GET / HTTP/1.1", "Host: x"),
            False,
        ),
        (
            "braces_sp_nameless_eq",
            "Cookie: sid=FirstCanary; {} = SecondVal; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "ok_paren_sp_nameless_eq",
            "Cookie: sid=FirstCanary; (ok) = SecondVal; other=SecondCanary",
            None,
            ("FirstCanary", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "braces_sp_auth_tok_mid",
            "Cookie: sid=FirstCanary; {} auth_tok; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "auth_tok", "SecondCanary"),
            (),
            True,
        ),
        (
            "ok_paren_sp_opaque_mid",
            "Cookie: sid=FirstCanary; (ok) Zx9KqPLm2v; other=SecondCanary",
            None,
            ("FirstCanary", "Zx9KqPLm2v", "SecondCanary"),
            (),
            True,
        ),
        (
            "ok_paren_sp_quoted_secret",
            'Cookie: sid=FirstCanary; (ok) "SecretCanary"; other=SecondCanary',
            None,
            ("FirstCanary", "SecretCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "quoted_then_braces_mid",
            'Cookie: sid=FirstCanary; "SecretA"{}; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecondCanary"),
            (),
            True,
        ),
        (
            "diag_sp_paren_ok_bad_pair",
            "Cookie: sid=FirstCanary; CARD_EXPIRED (ok) (bad=SecretB);"
            " other=SecondCanary",
            None,
            ("FirstCanary", "SecretB", "SecondCanary"),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "diag_sp_json_secret_mid",
            'Cookie: sid=FirstCanary; CARD_EXPIRED {"token":"SecretB"};'
            " other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED [REDACTED]",
            ("FirstCanary", "SecretB", "SecondCanary"),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "quoted_note_mid_pair",
            'Cookie: sid=FirstCanary; "quoted" note; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "sq_quoted_note_mid_pair",
            "Cookie: sid=FirstCanary; 'quoted' note; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "esc_dq_note_mid_pair",
            r"Cookie: sid=FirstCanary; \"esc\" note; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "unterminated_dq_mid_pair",
            'Cookie: sid=FirstCanary; "unterminated; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "unterminated_sq_mid_pair",
            "Cookie: sid=FirstCanary; 'unterminated; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "unterminated_dq_eol_redacted",
            'Cookie: sid=FirstCanary; "unterminated',
            "Cookie: [REDACTED]",
            ("FirstCanary", "unterminated"),
            (),
            True,
        ),
        (
            "unterminated_sq_eol_redacted",
            "Cookie: sid=FirstCanary; 'unterminated",
            "Cookie: [REDACTED]",
            ("FirstCanary", "unterminated"),
            (),
            True,
        ),
        (
            "card_expired_see_docs_eol_kept",
            "Cookie: sid=FirstCanary; CARD_EXPIRED (see docs)",
            "Cookie: [REDACTED]; CARD_EXPIRED (see docs)",
            ("FirstCanary",),
            ("CARD_EXPIRED (see docs)",),
            True,
        ),
        (
            "snake_user_pass_eol",
            "Cookie: sid=FirstCanary; user_pass",
            "Cookie: [REDACTED]",
            ("FirstCanary", "user_pass"),
            (),
            True,
        ),
        (
            "snake_client_cred_eol",
            "Cookie: sid=FirstCanary; client_cred",
            "Cookie: [REDACTED]",
            ("FirstCanary", "client_cred"),
            (),
            True,
        ),
        (
            "snake_temp_pass_eol",
            "Cookie: sid=FirstCanary; temp_pass",
            "Cookie: [REDACTED]",
            ("FirstCanary", "temp_pass"),
            (),
            False,
        ),
        (
            "snake_user_salt_eol",
            "Cookie: sid=FirstCanary; user_salt",
            "Cookie: [REDACTED]",
            ("FirstCanary", "user_salt"),
            (),
            False,
        ),
        (
            "snake_priv_cert_eol",
            "Cookie: sid=FirstCanary; priv_cert",
            "Cookie: [REDACTED]",
            ("FirstCanary", "priv_cert"),
            (),
            False,
        ),
        (
            "snake_timed_out_eol_kept",
            "Cookie: sid=FirstCanary; timed_out",
            "Cookie: [REDACTED]; timed_out",
            ("FirstCanary",),
            ("timed_out",),
            False,
        ),
        (
            "lead_ws_eq_was_rejected",
            "Cookie: sid = FirstCanary was rejected",
            "Cookie: [REDACTED] was rejected",
            ("FirstCanary",),
            ("was rejected",),
            True,
        ),
        (
            "lead_phpsessid_ws_eq_rejected_by_server",
            "Cookie: PHPSESSID = r2t5uvjq435r4q7ib3vtdjq120"
            " rejected by server",
            "Cookie: [REDACTED] rejected by server",
            ("r2t5uvjq435r4q7ib3vtdjq120",),
            ("rejected by server",),
            True,
        ),
        (
            "lead_session_id_ws_eq_expired",
            "Cookie: session_id = 9f8a7b6c5d4e3f2a1b0c expired",
            "Cookie: [REDACTED] expired",
            ("9f8a7b6c5d4e3f2a1b0c",),
            ("expired",),
            False,
        ),
        (
            "lead_request_had_ws_eq_and_failed",
            "The request had Cookie: sid = FirstCanary and failed",
            "The request had Cookie: [REDACTED] and failed",
            ("FirstCanary",),
            ("The request had Cookie:", "and failed"),
            True,
        ),
        (
            "lead_ws_eq_quoted_was_rejected",
            'Cookie: sid = "FirstCanary" was rejected',
            "Cookie: [REDACTED] was rejected",
            ("FirstCanary",),
            ("was rejected",),
            True,
        ),
        (
            "lead_ws_eq_is_expired",
            "Cookie: sid = FirstCanary is expired",
            "Cookie: [REDACTED] is expired",
            ("FirstCanary",),
            ("is expired",),
            False,
        ),
        (
            "lead_ws_eq_paren_expired",
            "Cookie: sid = FirstCanary (expired)",
            "Cookie: [REDACTED] (expired)",
            ("FirstCanary",),
            ("(expired)",),
            False,
        ),
        (
            "lead_ws_eq_comma_which_expired",
            "Cookie: sid = FirstCanary, which expired",
            "Cookie: [REDACTED], which expired",
            ("FirstCanary",),
            (", which expired",),
            False,
        ),
        (
            "lead_ws_eq_dash_expired",
            "Cookie: sid = FirstCanary - expired",
            "Cookie: [REDACTED] - expired",
            ("FirstCanary",),
            ("- expired",),
            False,
        ),
        (
            "lead_ws_eq_dot_retry_later",
            "Cookie: sid = FirstCanary. Retry later",
            "Cookie: [REDACTED] Retry later",
            ("FirstCanary",),
            ("Retry later",),
            False,
        ),
        (
            "lead_sp_eq_tight_was_rejected",
            "Cookie: sid =FirstCanary was rejected",
            "Cookie: [REDACTED] was rejected",
            ("FirstCanary",),
            ("was rejected",),
            False,
        ),
        (
            "lead_ws_eq_two_secrets",
            "Cookie: sid = Secret1 Secret2",
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "lead_ws_eq_rejected_nonreg",
            "Cookie: c9f8a7b6c5d4 = rejected",
            "Cookie: [REDACTED] = rejected",
            ("c9f8a7b6c5d4",),
            ("= rejected",),
            False,
        ),
        (
            "lead_ws_eq_rejected_by_server_nonreg",
            "Cookie: sid = rejected by server",
            "Cookie: [REDACTED] = rejected by server",
            (),
            ("= rejected by server",),
            False,
        ),
        (
            "lead_braces_sp_auth_tok_eol",
            "Cookie: {} auth_tok",
            "Cookie: [REDACTED] [REDACTED]",
            ("auth_tok",),
            (),
            True,
        ),
        (
            "semi_braces_sp_auth_tok_eol",
            "Cookie: sid=FirstCanary; {} auth_tok",
            "Cookie: [REDACTED]",
            ("FirstCanary", "auth_tok"),
            (),
            True,
        ),
        (
            "ok_paren_sp_opaque_eol",
            "Cookie: sid=FirstCanary; (ok) Zx9KqPLm2v",
            None,
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
        (
            "ok_paren_sp_user_pass_eol",
            "Cookie: sid=FirstCanary; (ok) user_pass",
            None,
            ("FirstCanary", "user_pass"),
            (),
            True,
        ),
        (
            "quoted_ok_sp_opaque_eol",
            'Cookie: sid=FirstCanary; "ok" Zx9KqPLm2v',
            'Cookie: [REDACTED]; "ok" [REDACTED]',
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
        (
            "quoted_secret_sp_bare_eq_mid",
            'Cookie: sid=FirstCanary; "SecretA" = SecondVal;'
            " other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "quoted_secret_sp_other_pair_mid",
            'Cookie: sid=FirstCanary; "SecretA" other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecondCanary"),
            (),
            True,
        ),
        (
            "diag_card_sp_other_pair_mid",
            "Cookie: sid=FirstCanary; CARD_EXPIRED other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "diag_card_sp_quoted_secret_mid",
            'Cookie: sid=FirstCanary; CARD_EXPIRED "SecretB";'
            " other=SecondCanary",
            "Cookie: [REDACTED]; CARD_EXPIRED [REDACTED]",
            ("FirstCanary", "SecretB", "SecondCanary"),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "lead_card_expired_sp_sid_pair",
            "Cookie: CARD_EXPIRED sid=SecondCanary",
            "Cookie: CARD_EXPIRED [REDACTED]",
            ("SecondCanary",),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "semi_unclosed_multi_token_quote_eol",
            'Cookie: sid=FirstCanary; "unclosed secret',
            "Cookie: [REDACTED]",
            ("FirstCanary", "unclosed", "secret"),
            (),
            True,
        ),
        (
            "same_line_req_dump_preserves_req1",
            "req0 Cookie: theme=dark; req1 Cookie: sid=SecretCanary1;"
            " theme=dark; req2 done",
            "req0 Cookie: [REDACTED]; req1 Cookie: [REDACTED]; req2 done",
            ("SecretCanary1",),
            ("req0 Cookie:", "req1 Cookie:", "req2 done"),
            False,
        ),
        (
            "word_bounded_mycookie_not_nested_hdr",
            "Cookie: sid=FirstCanary; mycookie: ok; other=SecondCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            False,
        ),
        (
            "leading_quoted_secret_bare_eq_mid",
            'Cookie: "SecretA" = SecondVal; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("SecretA", "SecondVal", "SecondCanary"),
            (),
            True,
        ),
        (
            "snake_reset_code_redacted",
            "Cookie: sid=FirstCanary; reset_code",
            "Cookie: [REDACTED]",
            ("FirstCanary", "reset_code"),
            (),
            True,
        ),
        (
            "snake_verify_code_redacted",
            "Cookie: sid=FirstCanary; verify_code",
            "Cookie: [REDACTED]",
            ("FirstCanary", "verify_code"),
            (),
            False,
        ),
        (
            "snake_exit_code_kept",
            "Cookie: sid=FirstCanary; exit_code",
            "Cookie: [REDACTED]; exit_code",
            ("FirstCanary",),
            ("exit_code",),
            False,
        ),
        (
            "snake_http_code_kept",
            "Cookie: sid=FirstCanary; http_code",
            "Cookie: [REDACTED]; http_code",
            ("FirstCanary",),
            ("http_code",),
            False,
        ),
        (
            "snake_response_code_kept",
            "Cookie: sid=FirstCanary; response_code",
            "Cookie: [REDACTED]; response_code",
            ("FirstCanary",),
            ("response_code",),
            False,
        ),
        (
            "snake_reason_code_kept",
            "Cookie: sid=FirstCanary; reason_code",
            "Cookie: [REDACTED]; reason_code",
            ("FirstCanary",),
            ("reason_code",),
            False,
        ),
        (
            "snake_result_code_kept",
            "Cookie: sid=FirstCanary; result_code",
            "Cookie: [REDACTED]; result_code",
            ("FirstCanary",),
            ("result_code",),
            False,
        ),
        (
            "snake_diag_code_kept",
            "Cookie: sid=FirstCanary; diag_code",
            "Cookie: [REDACTED]; diag_code",
            ("FirstCanary",),
            ("diag_code",),
            False,
        ),
        (
            "snake_grpc_code_kept",
            "Cookie: sid=FirstCanary; grpc_code",
            "Cookie: [REDACTED]; grpc_code",
            ("FirstCanary",),
            ("grpc_code",),
            False,
        ),
        (
            "snake_smtp_code_kept",
            "Cookie: sid=FirstCanary; smtp_code",
            "Cookie: [REDACTED]; smtp_code",
            ("FirstCanary",),
            ("smtp_code",),
            False,
        ),
    ]

    for idx_sec, (sec_mid, sec_toks) in enumerate(
        (
            ("pin is 2019", ("2019",)),
            ("code 4821", ("4821",)),
            ("code is 2024", ("2024",)),
            ("pin 4821", ("4821",)),
            ("details 4821", ("4821",)),
            ("otp 2088", ("2088",)),
            ("after 4821", ("4821",)),
            ("auth 2025", ("2025",)),
            ("session key swordfish", ("swordfish",)),
            ("passphrase swordfish", ("swordfish",)),
        )
    ):
      cases.append(
          (
              f"sec_mid_{idx_sec}",
              f"Cookie: sid=FirstCanary; {sec_mid}; other=SecondCanary",
              "Cookie: [REDACTED]",
              ("FirstCanary", *sec_toks, "SecondCanary"),
              (),
              False,
          )
      )
      cases.append(
          (
              f"sec_brace_{idx_sec}",
              f"Cookie: sid=FirstCanary; {{CARD_EXPIRED, {sec_mid}}}; other=SecondCanary",
              "Cookie: [REDACTED]",
              ("FirstCanary", *sec_toks, "SecondCanary"),
              (),
              False,
          )
      )

    for idx_d, diag in enumerate(bare_diags):
      cases.append(
          (
              f"bare_diag_mid_{idx_d}",
              f"Cookie: sid=FirstCanary; {diag}; other=SecondCanary",
              f"Cookie: [REDACTED]; {diag}; [REDACTED]",
              ("FirstCanary", "SecondCanary"),
              (diag,),
              idx_d == 0,
          )
      )

    for idx_p, pdiag in enumerate(paren_diags):
      cases.append(
          (
              f"paren_diag_eol_{idx_p}",
              f"Cookie: sid=FirstCanary; {pdiag}",
              f"Cookie: [REDACTED]; {pdiag}",
              ("FirstCanary",),
              (pdiag,),
              idx_p == 0,
          )
      )
      cases.append(
          (
              f"paren_diag_mid_{idx_p}",
              f"Cookie: sid=FirstCanary; {pdiag}; other=SecondCanary",
              f"Cookie: [REDACTED]; {pdiag}; [REDACTED]",
              ("FirstCanary", "SecondCanary"),
              (pdiag,),
              False,
          )
      )

    for tok in snake_eol_tokens:
      cases.append(
          (
              f"snake_eol_{tok}",
              f"Cookie: sid=FirstCanary; {tok}",
              "Cookie: [REDACTED]",
              ("FirstCanary", tok),
              (),
              tok == "auth_tok",
          )
      )
      cases.append(
          (
              f"snake_card_eol_{tok}",
              f"Cookie: sid=FirstCanary; CARD_EXPIRED; {tok}",
              "Cookie: [REDACTED]; CARD_EXPIRED; [REDACTED]",
              ("FirstCanary", tok),
              ("CARD_EXPIRED",),
              False,
          )
      )

    self._assert_cookie_four_mode_matrix(cases)

    # Seeded differential check for _compute_cookie_line_last_edq.
    f_edq = te_mod._compute_cookie_line_last_edq
    rng = random.Random(20260616)
    chunks = (
        r"Cookie: (\"x\") a=b\n",
        r'Cookie: (a="1) \n (b=\"2\")\r',
        r"Cookie: (a=\"1\") \\n (b=\"2\") ",
        r'Cookie: (a="1) " (b=\"2\")\n',
    )
    fuzz_text = "".join(rng.choice(chunks) for _ in range(400))
    fuzz_positions = [rng.randrange(0, len(fuzz_text)) for _ in range(20000)]
    fuzz_memo: dict[object, object] = {}
    for pos in fuzz_positions:
      esc_flag = rng.choice((False, True))
      self.assertEqual(
          f_edq(fuzz_text, pos, in_escaped_json=esc_flag, edq_memo=fuzz_memo),
          f_edq(fuzz_text, pos, in_escaped_json=esc_flag, edq_memo=None),
      )

    # 8,000-span bisect timing across forward/reverse/random/interleave plus
    # multi-line 2k vs 8k forward O(N) scaling.
    for variant_8k, seg_8k in (
        ("esc_dq", r'"a\"1\"" '),
        ("no_bs_dq", '"a"1"" '),
    ):
      line_8k = seg_8k * 8000
      starts_8k = [i * len(seg_8k) + 1 for i in range(8000)]
      half_8k = len(starts_8k) // 2
      orders_8k = {
          "forward": list(starts_8k),
          "reverse": list(reversed(starts_8k)),
          "interleave": [
              p
              for pair in zip(starts_8k[half_8k:], starts_8k[:half_8k])
              for p in pair
          ],
      }
      rnd_order = list(starts_8k)
      random.Random(8000).shuffle(rnd_order)
      orders_8k["random"] = rnd_order
      for ord_name, ord_positions in orders_8k.items():
        with self.subTest(edq_8k_variant=variant_8k, edq_8k_order=ord_name):
          warm_8k: dict[object, object] = {}
          for p in ord_positions:
            f_edq(line_8k, p, in_escaped_json=True, edq_memo=warm_8k)
          rep_times: list[float] = []
          for rep_idx in range(3):
            memo_8k: dict[object, object] = {}
            t0 = time.process_time()
            for p in ord_positions:
              f_edq(line_8k, p, in_escaped_json=True, edq_memo=memo_8k)
            rep_times.append(time.process_time() - t0)
            if rep_idx == 0:
              self.assertEqual(
                  f_edq(
                      line_8k,
                      ord_positions[0],
                      in_escaped_json=True,
                      edq_memo=memo_8k,
                  ),
                  f_edq(
                      line_8k,
                      ord_positions[0],
                      in_escaped_json=True,
                      edq_memo=None,
                  ),
              )
              self.assertEqual(
                  f_edq(
                      line_8k,
                      ord_positions[-1],
                      in_escaped_json=True,
                      edq_memo=memo_8k,
                  ),
                  f_edq(
                      line_8k,
                      ord_positions[-1],
                      in_escaped_json=True,
                      edq_memo=None,
                  ),
              )
          self.assertLess(statistics.median(rep_times), 2.0)

      ml_block = (seg_8k * 10) + "\n"
      ml_2k = ml_block * 200
      ml_8k = ml_block * 800
      ml_pos_2k = [
          b * len(ml_block) + i * len(seg_8k) + 1
          for b in range(200)
          for i in range(10)
      ]
      ml_pos_8k = [
          b * len(ml_block) + i * len(seg_8k) + 1
          for b in range(800)
          for i in range(10)
      ]
      with self.subTest(edq_multiline_forward_variant=variant_8k):
        warm_m2: dict[object, object] = {}
        for p in ml_pos_2k:
          f_edq(ml_2k, p, in_escaped_json=True, edq_memo=warm_m2)
        warm_m8: dict[object, object] = {}
        for p in ml_pos_8k:
          f_edq(ml_8k, p, in_escaped_json=True, edq_memo=warm_m8)
        t_m2: list[float] = []
        t_m8: list[float] = []
        for _ in range(3):
          memo_m2: dict[object, object] = {}
          t0 = time.process_time()
          for p in ml_pos_2k:
            f_edq(ml_2k, p, in_escaped_json=True, edq_memo=memo_m2)
          t_m2.append(time.process_time() - t0)
          memo_m8: dict[object, object] = {}
          t0 = time.process_time()
          for p in ml_pos_8k:
            f_edq(ml_8k, p, in_escaped_json=True, edq_memo=memo_m8)
          t_m8.append(time.process_time() - t0)
        med_m2 = statistics.median(t_m2)
        med_m8 = statistics.median(t_m8)
        self.assertLess(med_m8, 2.0)
        self.assertLess(med_m8 / max(med_m2, 0.01), 6.0)

    # Linear scaling for 64k bare braces and 4,000-segment mid-chains.
    braces_64k = (
        "Cookie: sid=FirstCanary; " + ("{}" * 32768) + "; other=SecondCanary"
    )
    out_64k, dt_64k = _timed_scrub_median_sec(scrub_sensitive_text, braces_64k)
    self.assertEqual(out_64k, "Cookie: [REDACTED]")
    self.assertLess(dt_64k, 2.5)

    for scale_name, mid_unit in (
        ("long_prose_mid", ("retry later " * 25) + "; "),
        ("port_8080_mid", "port 8080; "),
        ("ws_eq_mid", "= v; "),
    ):
      reps_1k = 100 if scale_name == "long_prose_mid" else 1000
      reps_4k = reps_1k * 4
      with self.subTest(mid_ratio_scale=scale_name):
        p_1k = (
            "Cookie: sid=FirstCanary; "
            + (mid_unit * reps_1k)
            + "other=SecondCanary"
        )
        p_4k = (
            "Cookie: sid=FirstCanary; "
            + (mid_unit * reps_4k)
            + "other=SecondCanary"
        )
        out_1k, dt_1k = _timed_scrub_median_sec(scrub_sensitive_text, p_1k)
        out_4k, dt_4k = _timed_scrub_median_sec(scrub_sensitive_text, p_4k)
        self.assertNotIn("FirstCanary", out_1k)
        self.assertNotIn("SecondCanary", out_1k)
        self.assertNotIn("FirstCanary", out_4k)
        self.assertNotIn("SecondCanary", out_4k)
        self.assertLess(dt_4k, 2.5)
        self.assertLess(dt_4k / max(dt_1k, 0.01), 6.0)

    for scale_name, mid_unit in (
        ("unterminated_dq_mid", '"y; '),
        ("unterminated_sq_mid", "'y; "),
        ("quoted_note_mid", '"quoted" note; '),
    ):
      with self.subTest(quote_mid_ratio_scale=scale_name):
        q_1k = "Cookie: a=1; " + (mid_unit * 1000) + "b=2"
        q_4k = "Cookie: a=1; " + (mid_unit * 4000) + "b=2"
        out_q1k, dt_q1k = _timed_scrub_median_sec(scrub_sensitive_text, q_1k)
        out_q4k, dt_q4k = _timed_scrub_median_sec(scrub_sensitive_text, q_4k)
        self.assertEqual(out_q1k, "Cookie: [REDACTED]")
        self.assertEqual(out_q4k, "Cookie: [REDACTED]")
        self.assertLess(dt_q4k, 2.5)
        self.assertLess(dt_q4k / max(dt_q1k, 0.01), 6.0)

    # Pruned snake parts keep only 4+-char items and exact 5 ContextVars.
    self.assertTrue(
        all(len(part) >= 4 for part in te_mod._COOKIE_OPAQUE_SNAKE_PARTS)
    )
    self.assertFalse(hasattr(te_mod, "_COOKIE_NAME_STOP_CHARS"))
    scrubber_cvars = [
        (name, obj)
        for name, obj in vars(te_mod).items()
        if isinstance(obj, contextvars.ContextVar)
    ]
    self.assertEqual(len(scrubber_cvars), 5)

    def _run_concurrent(idx: int) -> None:
      res = scrub_sensitive_text(
          f"Cookie: sid=Th{idx}Secret; (ok) (bad=Th{idx}B); other=Th{idx}C"
      )
      self.assertNotIn(f"Th{idx}", res)
      for _, cv in scrubber_cvars:
        self.assertIsNone(cv.get())

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
      list(pool.map(_run_concurrent, range(64)))
    for cvar_name, cvar in scrubber_cvars:
      with self.subTest(context_var_after=cvar_name):
        self.assertIsNone(cvar.get())

  def test_cookie_header_spaced_diag_quoted_lead_perf_and_compound_codes(
      self,
  ) -> None:
    """Covers spaced diag, ws_eq, semi-eol quotes, quoted-lead perf, codes."""
    import contextvars  # noqa: PLC0415

    from analytics import trajectory_extractor as te_mod  # noqa: PLC0415
    from analytics.trajectory_extractor import scrub_sensitive_text  # noqa: PLC0415

    cases: list[
        tuple[str, str, str | None, tuple[str, ...], tuple[str, ...], bool]
    ] = []

    # 1. Spaced post-first diagnostic KVs vs spaced sensitive sid/other.
    spaced_preserve = (
        (
            "Cookie: a=1; error = CARD_EXPIRED",
            "Cookie: [REDACTED]; error = CARD_EXPIRED",
            "error = CARD_EXPIRED",
        ),
        (
            "Cookie: a=1; status = ERR_TOO_MANY_REDIRECTS",
            "Cookie: [REDACTED]; status = ERR_TOO_MANY_REDIRECTS",
            "status = ERR_TOO_MANY_REDIRECTS",
        ),
        (
            "Cookie: a=1; status = expired",
            "Cookie: [REDACTED]; status = expired",
            "status = expired",
        ),
        (
            "Cookie: a=1; reason = rejected",
            "Cookie: [REDACTED]; reason = rejected",
            "reason = rejected",
        ),
        (
            "Cookie: a=1; error = CARD_EXPIRED; b=2",
            "Cookie: [REDACTED]; error = CARD_EXPIRED; [REDACTED]",
            "error = CARD_EXPIRED",
        ),
        (
            "Cookie: sid=abc; result = CARD_EXPIRED (code 402)",
            "Cookie: [REDACTED]; result = CARD_EXPIRED (code 402)",
            "result = CARD_EXPIRED (code 402)",
        ),
        (
            "Cookie: a=1; error =CARD_EXPIRED",
            "Cookie: [REDACTED]; error =CARD_EXPIRED",
            "error =CARD_EXPIRED",
        ),
        (
            "Set-Cookie: a=1; error = CARD_EXPIRED; Path=/",
            "Set-Cookie: [REDACTED]; error = CARD_EXPIRED; [REDACTED]",
            "error = CARD_EXPIRED;",
        ),
        (
            "Cookie: sid=FirstCanary; status\t=\tCARD_EXPIRED",
            "Cookie: [REDACTED]; status\t=\tCARD_EXPIRED",
            "status\t=\tCARD_EXPIRED",
        ),
        (
            "Cookie: sid=FirstCanary; samesite = lax; err = invalid_request",
            "Cookie: [REDACTED]; samesite = lax; err = invalid_request",
            "samesite = lax; err = invalid_request",
        ),
        (
            "Cookie: status = timed out after 5s",
            "Cookie: [REDACTED] = timed out after 5s",
            "= timed out after 5s",
        ),
        (
            "Cookie: session = has expired due to timeout",
            "Cookie: [REDACTED] = has expired due to timeout",
            "= has expired due to timeout",
        ),
    )
    for idx_s, (raw_text, exact_raw, must_keep_tail) in enumerate(
        spaced_preserve
    ):
      cases.append(
          (
              f"spaced_preserve_{idx_s}",
              raw_text,
              exact_raw,
              ("FirstCanary",),
              (must_keep_tail,),
              False,
          )
      )

    spaced_secret_cases = (
        (
            "Cookie: sid=FirstCanary; sid = SecondSecret",
            ("FirstCanary", "SecondSecret"),
            (),
        ),
        (
            "Cookie: sid=FirstCanary; other = SecondSecret",
            ("FirstCanary", "SecondSecret"),
            (),
        ),
        (
            "Cookie: c9f8a7b6c5d4 = rejected",
            ("c9f8a7b6c5d4",),
            ("rejected",),
        ),
        (
            "Cookie: sid = Secret1 Password",
            ("Secret1", "Password"),
            (),
        ),
        (
            "Cookie: sid = secret value",
            ("secret value", "value"),
            (),
        ),
        (
            'Cookie: sid = Secret1 "Secret2"',
            ("Secret1", "Secret2"),
            (),
        ),
    )
    for idx_ss, (raw_text, forbidden, must_keep) in enumerate(
        spaced_secret_cases
    ):
      cases.append(
          (
              f"spaced_secret_{idx_ss}",
              raw_text,
              None,
              forbidden,
              must_keep,
              False,
          )
      )

    # 2. Semi-EOL unclosed prose vs secret quotes across 4 serialization modes.
    semi_eol_cases = (
        (
            'Cookie: sid=FirstCanary; "request timed out',
            ("FirstCanary",),
            ('"request timed out',),
        ),
        (
            'Cookie: sid=FirstCanary; "see details in log',
            ("FirstCanary",),
            ('"see details in log',),
        ),
        (
            'Cookie: sid=FirstCanary; "unclosed secret',
            ("FirstCanary", "unclosed secret"),
            (),
        ),
        (
            "Cookie: sid=FirstCanary; \"user's SecretA",
            ("FirstCanary", "SecretA"),
            (),
        ),
        (
            'Cookie: sid=FirstCanary; "dir\\SecretA',
            ("FirstCanary", "SecretA"),
            (),
        ),
        (
            'Cookie: sid=FirstCanary; "multi ' + ("A" * 260),
            ("FirstCanary", "AAAA"),
            (),
        ),
    )
    for idx_se, (raw_text, forbidden, must_keep) in enumerate(semi_eol_cases):
      cases.append(
          (
              f"semi_eol_{idx_se}",
              raw_text,
              None,
              forbidden,
              must_keep,
              False,
          )
      )

    # 3. Leading diag + no_sep secrets, containers, and quoted colon KVs.
    diag_nosep_and_colon_cases = (
        ('Cookie: "ok" auth_tok', ("auth_tok",), ('"ok"',)),
        ('Cookie: "ok" Zx9KqPLm2v', ("Zx9KqPLm2v",), ('"ok"',)),
        ("Cookie: (ok) auth_tok", ("auth_tok",), ()),
        ("Cookie: (ok) Zx9KqPLm2v", ("Zx9KqPLm2v",), ()),
        ("Cookie: (ok) user_pass", ("user_pass",), ()),
        ('Cookie: (ok) "SecretB"', ("SecretB",), ()),
        ("Cookie: CARD_EXPIRED auth_tok", ("auth_tok",), ("CARD_EXPIRED",)),
        ("Cookie: CARD_EXPIRED Zx9KqPLm2v", ("Zx9KqPLm2v",), ("CARD_EXPIRED",)),
        ('Cookie: "ok" (bad=SecretB)', ("SecretB",), ('"ok"',)),
        (
            'Cookie: "ok" {bad=SecretB}; other=SecondCanary',
            ("SecretB", "SecondCanary"),
            ('"ok"',),
        ),
        (
            'Cookie: sid=FirstCanary; "SecretA": "SecretB"; other=SecondCanary',
            ("FirstCanary", "SecretA", "SecretB", "SecondCanary"),
            (),
        ),
        (
            'Cookie: "SecretA"=SecondVal',
            ("SecretA", "SecondVal"),
            (),
        ),
        (
            'Cookie: sid=FirstCanary; "Cookie": "SecretB"',
            ("FirstCanary", "SecretB"),
            ('"Cookie":',),
        ),
    )
    for idx_dn, (raw_text, forbidden, must_keep) in enumerate(
        diag_nosep_and_colon_cases
    ):
      cases.append(
          (
              f"diag_nosep_colon_{idx_dn}",
              raw_text,
              None,
              forbidden,
              must_keep,
              False,
          )
      )

    # 4. Compound code gating: safe diag codes vs reset/error_reset codes.
    for safe_code in (
        "error_code",
        "status_code",
        "result_code",
        "exit_code",
        "http_code",
        "ERR_TOO_MANY_REDIRECTS",
    ):
      cases.append(
          (
              f"safe_compound_{safe_code}",
              f"Cookie: sid=FirstCanary; {safe_code}",
              f"Cookie: [REDACTED]; {safe_code}",
              ("FirstCanary",),
              (safe_code,),
              False,
          )
      )

    for bad_code in ("code_reset", "error_reset_code"):
      cases.append(
          (
              f"bad_compound_{bad_code}",
              f"Cookie: sid=FirstCanary; {bad_code}",
              "Cookie: [REDACTED]",
              ("FirstCanary", bad_code),
              (),
              False,
          )
      )

    # 4b. Quote-glued suffixes, chained diags, colon KVs, and ws_eq tails.
    glued_and_chained_cases = (
        (
            "glued_dq_lead_secret",
            'Cookie: "a"SecretB',
            None,
            ("SecretB",),
            (),
            True,
        ),
        (
            "glued_dq_double_secret",
            'Cookie: "a""b"SecretC',
            None,
            ("SecretC",),
            (),
            True,
        ),
        (
            "glued_dq_adj_suffix_semi",
            'Cookie: "q"ADJACENT_DQ_SECRET_SUFFIX; b=2',
            "Cookie: [REDACTED]",
            ("ADJACENT_DQ_SECRET_SUFFIX", "b=2"),
            (),
            True,
        ),
        (
            "glued_dq_opaque_semi_sid",
            'Cookie: "q"Zx9KqPLm2v; sid=SECRET123',
            None,
            ("Zx9KqPLm2v", "SECRET123"),
            (),
            True,
        ),
        (
            "glued_sc_dq_opaque_semi_sid",
            'Set-Cookie: "q"Zx9KqPLm2v; sid=SECRET123; Path=/',
            None,
            ("Zx9KqPLm2v", "SECRET123", "Path=/"),
            (),
            True,
        ),
        (
            "glued_sq_opaque_semi_sid",
            "Cookie: 'q'Zx9KqPLm2v; sid=SECRET123",
            None,
            ("Zx9KqPLm2v", "SECRET123"),
            (),
            True,
        ),
        (
            "glued_dq_pair_direct",
            'Cookie: "q"sid=SECRET123',
            None,
            ("SECRET123",),
            (),
            True,
        ),
        (
            "glued_dq_bare_word_semi_sid",
            'Cookie: "q"x; sid=SECRET123',
            None,
            ("SECRET123",),
            (),
            True,
        ),
        (
            "glued_semi_ok_secret",
            'Cookie: sid=FirstCanary; "ok"SecretB',
            None,
            ("FirstCanary", "SecretB"),
            (),
            True,
        ),
        (
            "glued_semi_ab_secret",
            'Cookie: sid=FirstCanary; "a""b"SecretC',
            None,
            ("FirstCanary", "SecretC"),
            (),
            True,
        ),
        (
            "glued_semi_q_opaque",
            'Cookie: a=1; "q"Zx9KqPLm2v',
            "Cookie: [REDACTED]",
            ("Zx9KqPLm2v",),
            (),
            True,
        ),
        (
            "glued_semi_q_adj_suffix",
            'Cookie: a=1; "q"ADJACENT_DQ_SECRET_SUFFIX',
            "Cookie: [REDACTED]",
            ("ADJACENT_DQ_SECRET_SUFFIX",),
            (),
            True,
        ),
        (
            "glued_semi_sq_opaque",
            "Cookie: a=1; 'q'Zx9KqPLm2v",
            "Cookie: [REDACTED]",
            ("Zx9KqPLm2v",),
            (),
            True,
        ),
        (
            "glued_semi_edq_opaque",
            'Cookie: a=1; \\"q\\"Zx9KqPLm2v',
            "Cookie: [REDACTED]",
            ("Zx9KqPLm2v",),
            (),
            False,
        ),
        (
            "glued_semi_secret_q_trailing",
            'Cookie: sid=FirstCanary; "SecretA" trailing',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "trailing"),
            (),
            True,
        ),
        (
            "glued_rhs_dq_lead_secret",
            'Cookie: "a"="1"SecretB',
            "Cookie: [REDACTED]",
            ("SecretB",),
            (),
            True,
        ),
        (
            "glued_rhs_dq_semi_secret",
            'Cookie: sid=FirstCanary; "a"="1"SecretB',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretB"),
            (),
            True,
        ),
        (
            "glued_rhs_dq_adj_dq_semi",
            'Cookie: sid="val""ADJACENT_DQ_SECRET_SUFFIX"; b=2',
            "Cookie: [REDACTED]",
            ("ADJACENT_DQ_SECRET_SUFFIX", "b=2"),
            (),
            True,
        ),
        (
            "pres_semi_second_prose",
            'Cookie: sid=FirstCanary; "Second" prose',
            'Cookie: [REDACTED]; "Second" prose',
            ("FirstCanary",),
            ('"Second" prose',),
            False,
        ),
        (
            "pres_semi_see_docs_note",
            "Cookie: sid=FirstCanary; 'see docs' note",
            "Cookie: [REDACTED]; 'see docs' note",
            ("FirstCanary",),
            ("'see docs' note",),
            False,
        ),
        (
            "chained_diag_card_ok_other",
            'Cookie: CARD_EXPIRED "ok"; other=SecondCanary',
            'Cookie: CARD_EXPIRED "ok"; [REDACTED]',
            ("SecondCanary",),
            ("CARD_EXPIRED", '"ok"'),
            True,
        ),
        (
            "chained_diag_ok_ok_other",
            'Cookie: "ok" "ok"; other=SecondCanary',
            'Cookie: "ok" "ok"; [REDACTED]',
            ("SecondCanary",),
            ('"ok"',),
            True,
        ),
        (
            "chained_diag_card_ok_opaque",
            'Cookie: CARD_EXPIRED "ok" Zx9KqPLm2v',
            'Cookie: CARD_EXPIRED "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ("CARD_EXPIRED", '"ok"'),
            True,
        ),
        (
            "chained_diag_ok_ok_opaque",
            'Cookie: "ok" "ok" Zx9KqPLm2v',
            'Cookie: "ok" "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "chained_diag_paren_paren_auth",
            "Cookie: (ok) (ok) auth_tok",
            None,
            ("auth_tok",),
            (),
            True,
        ),
        (
            "chained_diag_paren_ok_opaque",
            'Cookie: (ok) "ok" Zx9KqPLm2v',
            None,
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "pres_chained_card_ok_only",
            'Cookie: CARD_EXPIRED "ok"',
            'Cookie: CARD_EXPIRED "ok"',
            (),
            ('CARD_EXPIRED "ok"',),
            False,
        ),
        (
            "quoted_colon_mid_auth_hdr",
            (
                'Cookie: sid=FirstCanary; "Authorization": "Bearer SecretTok";'
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretTok", "SecondCanary"),
            (),
            True,
        ),
        (
            "quoted_colon_mid_container_val",
            (
                'Cookie: sid=FirstCanary; "SecretA": {bad=SecretB};'
                " other=SecondCanary"
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecretB", "SecondCanary"),
            (),
            True,
        ),
        (
            "quoted_colon_lead_semi",
            'Cookie: "SecretA": "SecretB"; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("SecretA", "SecretB", "SecondCanary"),
            (),
            True,
        ),
        (
            "quoted_colon_comma_semi",
            'Cookie: sid=FirstCanary, "SecretA": "SecretB"; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecretB", "SecondCanary"),
            (),
            True,
        ),
        (
            "pres_quoted_colon_comma_status",
            'Cookie: sid=FirstCanary, "status": "CARD_EXPIRED"',
            'Cookie: [REDACTED], "status": "CARD_EXPIRED"',
            ("FirstCanary",),
            ('"status": "CARD_EXPIRED"',),
            False,
        ),
        (
            "pres_quoted_colon_comma_status_semi",
            'Cookie: sid=FirstCanary, "status": "CARD_EXPIRED"; b=2',
            'Cookie: [REDACTED], "status": "CARD_EXPIRED"; [REDACTED]',
            ("FirstCanary", "b=2"),
            ('"status": "CARD_EXPIRED"',),
            False,
        ),
        (
            "lead_ws_eq_status_timed_out_sid",
            "Cookie: status = timed out after 5s; sid = FirstCanary",
            "Cookie: [REDACTED] = timed out after 5s; [REDACTED]",
            ("FirstCanary",),
            ("= timed out after 5s",),
            True,
        ),
        (
            "lead_ws_eq_status_timed_out_session_id",
            "Cookie: status = timed out after 5s; session_id = FirstCanary",
            "Cookie: [REDACTED] = timed out after 5s; [REDACTED]",
            ("FirstCanary",),
            ("= timed out after 5s",),
            True,
        ),
        (
            "lead_ws_eq_session_expired_session_id",
            "Cookie: session = has expired due to timeout; session_id ="
            " FirstCanary",
            "Cookie: [REDACTED] = has expired due to timeout; [REDACTED]",
            ("FirstCanary",),
            ("= has expired due to timeout",),
            True,
        ),
        (
            "lead_ws_eq_error_card_logged_sid",
            "Cookie: error = CARD_EXPIRED was logged; sid = FirstCanary",
            "Cookie: [REDACTED] = CARD_EXPIRED was logged; [REDACTED]",
            ("FirstCanary",),
            ("= CARD_EXPIRED was logged",),
            True,
        ),
        (
            "lead_ws_eq_status_expired_other",
            "Cookie: status = expired; other=SecondCanary",
            "Cookie: [REDACTED] = expired; [REDACTED]",
            ("SecondCanary",),
            ("= expired",),
            True,
        ),
        (
            "mid_ws_eq_status_timed_out_sid",
            "Cookie: a=1; status = timed out after 5s; sid = FirstCanary",
            "Cookie: [REDACTED]; status = timed out after 5s; [REDACTED]",
            ("FirstCanary",),
            ("status = timed out after 5s",),
            True,
        ),
        (
            "lead_ws_eq_sid_ok_canary",
            "Cookie: sid = ok FirstCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "lead_ws_eq_sid_failed_canary",
            "Cookie: sid = failed FirstCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "lead_ws_eq_x_failed_opaque",
            "Cookie: x = failed Zx9KqPLm2v",
            "Cookie: [REDACTED]",
            ("Zx9KqPLm2v",),
            (),
            True,
        ),
        (
            "lead_ws_eq_foo_ok_canary",
            "Cookie: foo = ok FirstCanary",
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "paren_ok_auth_tok",
            'Cookie: "ok" (auth_tok)',
            'Cookie: "ok" [REDACTED]',
            ("auth_tok",),
            ('"ok"',),
            True,
        ),
        (
            "paren_ok_quoted_secret",
            'Cookie: (ok) ("SecretB")',
            None,
            ("SecretB",),
            (),
            True,
        ),
        (
            "paren_card_auth_tok",
            "Cookie: CARD_EXPIRED (auth_tok)",
            "Cookie: CARD_EXPIRED [REDACTED]",
            ("auth_tok",),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "unclosed_two_words_timed_out",
            'Cookie: sid=FirstCanary; "timed out',
            'Cookie: [REDACTED]; "timed out',
            ("FirstCanary",),
            ('"timed out',),
            False,
        ),
        (
            "unclosed_two_words_see_log",
            'Cookie: sid=FirstCanary; "see log',
            'Cookie: [REDACTED]; "see log',
            ("FirstCanary",),
            ('"see log',),
            False,
        ),
        (
            "ws_eq_top_secret_value",
            "Cookie: sid = top secret value",
            "Cookie: [REDACTED]",
            ("top", "secret", "value"),
            (),
            True,
        ),
        (
            "ws_eq_my_secret_value",
            "Cookie: sid = my secret value",
            "Cookie: [REDACTED]",
            ("secret", "value"),
            (),
            True,
        ),
        (
            "ws_eq_secret_reset",
            "Cookie: sid = Secret1 reset",
            "Cookie: [REDACTED]",
            ("Secret1", "reset"),
            (),
            True,
        ),
        (
            "ws_eq_secret_expired_keep",
            "Cookie: sid = Secret1 expired",
            "Cookie: [REDACTED] expired",
            ("Secret1",),
            ("expired",),
            False,
        ),
        (
            "glued_rhs_edq_semi_secret",
            'Cookie: sid="val"\\"Secret1 Secret2\\"; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2", "SecondCanary"),
            (),
            False,
        ),
        (
            "glued_rhs_dq_eol_adj_suffix",
            'Cookie: sid="val""ADJACENT_DQ_SECRET_SUFFIX"',
            "Cookie: [REDACTED]",
            ("ADJACENT_DQ_SECRET_SUFFIX",),
            (),
            True,
        ),
        (
            "glued_dq_double_a_secret_b",
            'Cookie: "a""SecretB"',
            "Cookie: [REDACTED]",
            ("SecretB",),
            (),
            True,
        ),
        (
            "glued_semi_dq_double_a_secret_b",
            'Cookie: sid=FirstCanary; "a""SecretB"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretB"),
            (),
            True,
        ),
        (
            "diag_ok_space_quoted_secret_b",
            'Cookie: "ok" "SecretB"',
            'Cookie: "ok" [REDACTED]',
            ("SecretB",),
            ('"ok"',),
            True,
        ),
        (
            "unicode_digits_status_quoted",
            'Cookie: a=1; status="\u00b2\u00b2\u00b2"',
            "Cookie: [REDACTED]",
            ("\u00b2\u00b2\u00b2",),
            (),
            False,
        ),
        (
            "unicode_digits_status_bare",
            "Cookie: a=1; status=\u00b2\u00b2\u00b2",
            "Cookie: [REDACTED]",
            ("\u00b2\u00b2\u00b2",),
            (),
            False,
        ),
        (
            "unicode_digits_status_colon_quoted",
            'Cookie: sid=FirstCanary, "status": "\u00b2\u00b2\u00b2"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "\u00b2\u00b2\u00b2", "b=2"),
            (),
            False,
        ),
        (
            "colon_extra_note_secret_redacted",
            'Cookie: sid=FirstCanary, "note": "FirstCanary"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "b=2"),
            (),
            True,
        ),
        (
            "colon_extra_message_opaque_redacted",
            'Cookie: sid=FirstCanary, "message": "Zx9KqPLm2v"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v", "b=2"),
            (),
            True,
        ),
        (
            "colon_extra_note_sq_opaque",
            'Cookie: sid=FirstCanary, "note": "\'a1b2c3d4e5\'"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "a1b2c3d4e5", "b=2"),
            (),
            True,
        ),
        (
            "colon_extra_note_semi_ok",
            'Cookie: sid=FirstCanary, "note": "FirstCanary; ok"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "b=2"),
            (),
            True,
        ),
        (
            "colon_extra_note_eq_val",
            'Cookie: sid=FirstCanary, "note": "foo=Zx9KqPLm2v"; b=2',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v", "b=2"),
            (),
            True,
        ),
        (
            "closed_semi_eol_comma_opaque",
            'Cookie: sid=FirstCanary; "Zx9KqPLm2v, note"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
        (
            "closed_semi_eol_semi_opaque",
            'Cookie: sid=FirstCanary; "Zx9KqPLm2v; note"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
        (
            "closed_semi_eol_bang_trailing",
            'Cookie: sid=FirstCanary; "Zx9KqPLm2v!" trailing',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v", "trailing"),
            (),
            True,
        ),
        (
            "closed_semi_eol_sq_wrapped_prose",
            "Cookie: sid=FirstCanary; \"'Zx9KqPLm2v'\" prose",
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v", "prose"),
            (),
            True,
        ),
        (
            "pres_semi_user_apos_log",
            'Cookie: sid=FirstCanary; "user\'s log"',
            'Cookie: [REDACTED]; "user\'s log"',
            ("FirstCanary",),
            ('"user\'s log"',),
            False,
        ),
        (
            "pres_semi_see_docs_standalone",
            "Cookie: sid=FirstCanary; 'see docs'",
            "Cookie: [REDACTED]; 'see docs'",
            ("FirstCanary",),
            ("'see docs'",),
            False,
        ),
        (
            "pres_semi_see_log_standalone",
            'Cookie: sid=FirstCanary; "see log"',
            'Cookie: [REDACTED]; "see log"',
            ("FirstCanary",),
            ('"see log"',),
            False,
        ),
        (
            "pres_semi_trailing_bs_see_docs_note",
            "Cookie: sid=FirstCanary; 'see docs'\\ note",
            "Cookie: [REDACTED]; 'see docs'\\ note",
            ("FirstCanary",),
            ("'see docs'\\ note",),
            False,
        ),
        (
            "pres_semi_see_docs_period",
            "Cookie: sid=FirstCanary; 'see docs'.",
            "Cookie: [REDACTED]; 'see docs'.",
            ("FirstCanary",),
            ("'see docs'.",),
            False,
        ),
        (
            "pres_semi_see_log_period",
            'Cookie: sid=FirstCanary; "see log".',
            'Cookie: [REDACTED]; "see log".',
            ("FirstCanary",),
            ('"see log".',),
            False,
        ),
        (
            "pres_rhs_period_next",
            'Cookie: sid="FirstCanary". Next',
            "Cookie: [REDACTED]. Next",
            ("FirstCanary",),
            (". Next",),
            True,
        ),
        (
            "pres_rhs_adjacent_paren_note",
            'Cookie: sid="FirstCanary"(see note)',
            "Cookie: [REDACTED](see note)",
            ("FirstCanary",),
            ("(see note)",),
            True,
        ),
        (
            "glued_rhs_dq_multiword_semi_secret",
            'Cookie: sid="val""Secret1 Secret2"; other=SecondCanary',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2", "SecondCanary"),
            (),
            True,
        ),
        (
            "redact_rhs_adjacent_paren_secret",
            'Cookie: sid="FirstCanary"(secret_tok)',
            "Cookie: [REDACTED]",
            ("FirstCanary", "secret_tok"),
            (),
            True,
        ),
        (
            "pres_lead_card_expired_period",
            'Cookie: "CARD_EXPIRED".',
            'Cookie: "[REDACTED]".',
            (),
            (".",),
            False,
        ),
        (
            "paren_semi_opaque_note",
            'Cookie: "ok" (Zx9KqPLm2v; note)',
            'Cookie: "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "paren_card_semi_auth_tok",
            "Cookie: CARD_EXPIRED (auth_tok; note)",
            "Cookie: CARD_EXPIRED [REDACTED]",
            ("auth_tok",),
            ("CARD_EXPIRED",),
            True,
        ),
        (
            "paren_mid_semi_opaque_note",
            "Cookie: sid=FirstCanary; (Zx9KqPLm2v; note)",
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
        (
            "paren_comma_opaque_nospace",
            'Cookie: "ok" (Zx9KqPLm2v,note)',
            'Cookie: "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "paren_nested_bracket_auth_tok",
            'Cookie: "ok" ([auth_tok])',
            'Cookie: "ok" [REDACTED]',
            ("auth_tok",),
            ('"ok"',),
            True,
        ),
        (
            "paren_nested_paren_auth_tok",
            'Cookie: "ok" ((auth_tok))',
            'Cookie: "ok" [REDACTED]',
            ("auth_tok",),
            ('"ok"',),
            True,
        ),
        (
            "paren_sq_wrapped_opaque_note",
            "Cookie: \"ok\" ('Zx9KqPLm2v' note)",
            'Cookie: "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "paren_colon_timestamp_opaque",
            'Cookie: "ok" (12:30 Zx9KqPLm2v)',
            'Cookie: "ok" [REDACTED]',
            ("Zx9KqPLm2v",),
            ('"ok"',),
            True,
        ),
        (
            "paren_colon_step_auth_tok",
            'Cookie: "ok" (step 1: auth_tok)',
            'Cookie: "ok" [REDACTED]',
            ("auth_tok",),
            ('"ok"',),
            True,
        ),
        (
            "closed_semi_tail_comma_opaque",
            'Cookie: sid=FirstCanary; "Second" Zx9KqPLm2v,note',
            "Cookie: [REDACTED],note",
            ("FirstCanary", "Zx9KqPLm2v"),
            (",note",),
            False,
        ),
        (
            "ws_eq_crit_was_logged_quoted",
            'Cookie: sid = CARD_EXPIRED was logged "FirstCanary"',
            "Cookie: [REDACTED]",
            ("FirstCanary",),
            (),
            True,
        ),
        (
            "ws_eq_crit_was_logged_quoted_semi",
            (
                "Cookie: sid = CARD_EXPIRED was logged "
                '"FirstCanary"; other=SecondCanary'
            ),
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecondCanary"),
            (),
            True,
        ),
        (
            "pres_semi_paren_comma_colon_status",
            'Cookie: sid=FirstCanary; (ok), "status": "CARD_EXPIRED"',
            'Cookie: [REDACTED]; (ok), "status": "CARD_EXPIRED"',
            ("FirstCanary",),
            ('(ok), "status": "CARD_EXPIRED"',),
            False,
        ),
        (
            "pres_semi_paren_comma_hello_world",
            'Cookie: sid=FirstCanary; (ok), "hello"world; status=CARD_EXPIRED',
            'Cookie: [REDACTED]; (ok), "hello"world; status=CARD_EXPIRED',
            ("FirstCanary",),
            ('(ok), "hello"world; status=CARD_EXPIRED',),
            False,
        ),
        (
            "glued_lead_a_secret_multi",
            'Cookie: "a""Secret1 Secret2"',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "glued_lead_ok_secret_multi",
            'Cookie: "ok""Secret1 Secret2"',
            'Cookie: "ok"[REDACTED]',
            ("Secret1", "Secret2"),
            ('"ok"',),
            True,
        ),
        (
            "glued_semi_ok_secret_multi",
            'Cookie: sid=FirstCanary; "ok""Secret1 Secret2"',
            'Cookie: [REDACTED]; "ok"[REDACTED]',
            ("FirstCanary", "Secret1", "Secret2"),
            ('"ok"',),
            True,
        ),
        (
            "glued_comma_a_secret_multi",
            'Cookie: sid=FirstCanary, "a""Secret1 Secret2"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "glued_lead_comma_b_secret_multi",
            'Cookie: "a", "b""Secret1 Secret2"',
            "Cookie: [REDACTED]",
            ("Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "glued_semi_comma_b_secret_multi",
            'Cookie: sid=FirstCanary; "a", "b""Secret1 Secret2"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "pres_semi_card_expired_see_docs",
            'Cookie: sid=FirstCanary; "CARD_EXPIRED" "see docs"',
            'Cookie: [REDACTED]; "CARD_EXPIRED" "see docs"',
            ("FirstCanary",),
            ('"CARD_EXPIRED" "see docs"',),
            False,
        ),
        (
            "pres_semi_error_see_docs",
            'Cookie: sid=FirstCanary; "error" "see docs"',
            'Cookie: [REDACTED]; "error" "see docs"',
            ("FirstCanary",),
            ('"error" "see docs"',),
            False,
        ),
        (
            "redact_semi_card_expired_secret_multi",
            'Cookie: sid=FirstCanary; "CARD_EXPIRED" "Secret1 Secret2"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Secret1", "Secret2"),
            (),
            True,
        ),
        (
            "semi_eol_colon_secret_redact",
            'Cookie: sid=FirstCanary; "SecretA: SecretB"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "SecretA", "SecretB"),
            (),
            True,
        ),
        (
            "semi_eol_colon_opaque_redact",
            'Cookie: sid=FirstCanary; "error: Zx9KqPLm2v"',
            "Cookie: [REDACTED]",
            ("FirstCanary", "Zx9KqPLm2v"),
            (),
            True,
        ),
    )
    cases.extend(glued_and_chained_cases)

    for key_tok in ("result", "status_code"):
      cases.append(
          (
              f"spaced_diag_{key_tok}_redirects",
              f"Cookie: a=1; {key_tok} = ERR_TOO_MANY_REDIRECTS",
              f"Cookie: [REDACTED]; {key_tok} = ERR_TOO_MANY_REDIRECTS",
              (),
              (f"{key_tok} = ERR_TOO_MANY_REDIRECTS",),
              False,
          )
      )

    for code_key in (
        "error",
        "status",
        "reason",
        "result",
        "error_code",
        "status_code",
    ):
      cases.append(
          (
              f"spaced_diag_{code_key}_503",
              f"Cookie: a=1; {code_key} = 503",
              f"Cookie: [REDACTED]; {code_key} = 503",
              (),
              (f"{code_key} = 503",),
              False,
          )
      )

    for fail_code in (
        "rejected_code",
        "expired_code",
        "failed_code",
        "invalid_code",
        "timeout_code",
        "status_code",
        "result_code",
    ):
      cases.append(
          (
              f"safe_failure_{fail_code}",
              f"Cookie: a=1; {fail_code}; b=2",
              f"Cookie: [REDACTED]; {fail_code}; [REDACTED]",
              (),
              (fail_code,),
              False,
          )
      )

    for bad_c in ("status_reset_code", "valid_code", "mfa_200_code"):
      cases.append(
          (
              f"bad_compound_extra_{bad_c}",
              f"Cookie: a=1; {bad_c}; b=2",
              "Cookie: [REDACTED]",
              (bad_c,),
              (),
              True,
          )
      )

    self._assert_cookie_four_mode_matrix(cases)
    trunc_ej = scrub_sensitive_text(r'{"log": "Cookie: sid=\"val\"\"Secret1')
    self.assertNotIn("Secret1", trunc_ej)
    trunc_json_cookie = scrub_sensitive_text(
        '{"Cookie": "sid=\'FirstCanary\'", "Authorization": "Bearer SecretTok'
    )
    self.assertNotIn("FirstCanary", trunc_json_cookie)
    self.assertNotIn("SecretTok", trunc_json_cookie)
    self.assertEqual(
        scrub_sensitive_text(
            'Cookie: sid=FirstCanary, "status": "\u00b2\u00b2\u00b2"'
        ),
        'Cookie: [REDACTED], "status": "\u00b2\u00b2\u00b2"',
    )
    bs_q = chr(92) + '"'
    self.assertEqual(
        scrub_sensitive_text(f'Cookie: sid="val"{bs_q}Secret1'),
        "Cookie: [REDACTED]",
    )
    ej_trunc = f'{{"log": "Cookie: sid=\'val\'{bs_q}Secret1'
    self.assertNotIn("Secret1", scrub_sensitive_text(ej_trunc))
    ej_adj = f"Cookie: sid='val'{bs_q}ADJACENT_DQ_SECRET_SUFFIX{bs_q}"
    self.assertEqual(
        te_mod._consume_cookie_header_value(ej_adj, 8, in_escaped_json=True),
        (len(ej_adj), "[REDACTED]"),
    )
    ej_semi = f"Cookie: sid='val'{bs_q}Secret1{bs_q}; other=SecondCanary"
    self.assertEqual(
        te_mod._consume_cookie_header_value(ej_semi, 8, in_escaped_json=True),
        (len(ej_semi), "[REDACTED]"),
    )
    ej_nl = (
        f"Cookie: sid=FirstCanary; {bs_q}SecretA{bs_q}: SecretB"
        + chr(92)
        + "nINFO: healthy"
    )
    self.assertEqual(
        te_mod._consume_cookie_header_value(ej_nl, 8, in_escaped_json=True),
        (ej_nl.find(chr(92) + "nINFO"), "[REDACTED]"),
    )
    for glued_esc in (
        f'Cookie: "a"{bs_q}Secret1',
        f'Cookie: sid=FirstCanary; "a"{bs_q}Secret1',
        f'Cookie: sid=FirstCanary, "a"{bs_q}Secret1',
        f'Cookie: sid=FirstCanary; "a", "b"{bs_q}Secret1',
        "Cookie: 'a'" + '"_Secret1',
        f'Cookie: "a"{bs_q}_Secret1',
        f'Cookie: "a"{bs_q}-Secret1',
        f'Cookie: "a"{bs_q}/Secret1',
        f'Cookie: sid=FirstCanary, "a"{bs_q}_Secret1',
        f'Cookie: sid=FirstCanary; "a", "b"{bs_q}_Secret1',
        'Cookie: "a""_Secret1 Secret2"',
        'Cookie: "a"" Secret1 Secret2"',
    ):
      self.assertEqual(scrub_sensitive_text(glued_esc), "Cookie: [REDACTED]")
    sq_a = "'a'"
    sq_val = "'val'"
    self.assertEqual(
        scrub_sensitive_text(f'{{"log": "Cookie: {sq_a}{bs_q}Secret1'),
        '{"log": "Cookie: [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text(f'{{"log": "Cookie: {sq_a}{bs_q}_Secret1'),
        '{"log": "Cookie: [REDACTED]',
    )
    bs3_q = (chr(92) * 3) + '"'
    self.assertEqual(
        scrub_sensitive_text(f'{{"log": "Cookie: {sq_a}{bs3_q}Secret1"}}'),
        '{"log":"Cookie: [REDACTED]"}',
    )
    trunc_pad = "x" * 590000
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} Cookie: sid={sq_val}{bs_q}Secret1 Secret2'
        ),
        f'{{"log": "{trunc_pad} Cookie: [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} Cookie: sid={sq_val}{bs_q}_Secret1'
        ),
        f'{{"log": "{trunc_pad} Cookie: [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} Cookie: {bs_q}a{bs_q}'
            f'{bs_q}_Secret1 Secret2{bs_q}"}}'
        ),
        f'{{"log": "{trunc_pad} Cookie: [REDACTED]"}}',
    )
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} Cookie: {bs_q}a{bs_q}'
            f'{bs_q} Secret1 Secret2{bs_q}"}}'
        ),
        f'{{"log": "{trunc_pad} Cookie: [REDACTED]"}}',
    )
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} Cookie: sid=FirstCanary, {bs_q}a{bs_q}'
            f'{bs_q}_Secret1 Secret2{bs_q}"}}'
        ),
        f'{{"log": "{trunc_pad} Cookie: [REDACTED]"}}',
    )
    self.assertEqual(
        scrub_sensitive_text(
            f'{{"log": "{trunc_pad} {bs_q}Cookie{bs_q}: '
            f'{bs_q}sid={sq_val}{bs_q}, {bs_q}other{bs_q}: {bs_q}ok{bs_q}"}}'
        ),
        f'{{"log": "{trunc_pad} {bs_q}Cookie{bs_q}: {bs_q}[REDACTED]{bs_q}, '
        f'{bs_q}other{bs_q}: {bs_q}ok{bs_q}"}}',
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "Second" "see docs"'),
        'Cookie: "[REDACTED]" "see docs"',
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "ok" "Second" "see docs"'),
        'Cookie: "[REDACTED]" "Second" "see docs"',
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "a" "b"foo'),
        'Cookie: "[REDACTED]" "b"foo',
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "a" "see docs"foo'),
        'Cookie: "[REDACTED]" "see docs"foo',
    )
    glued_small, cpu_glued_s = _timed_scrub_median_sec(
        scrub_sensitive_text, "Cookie: " + ('"a"' * 250) + '"Secret1 Secret2"'
    )
    glued_large, cpu_glued_l = _timed_scrub_median_sec(
        scrub_sensitive_text, "Cookie: " + ('"a"' * 1000) + '"Secret1 Secret2"'
    )
    self.assertEqual(glued_small, "Cookie: [REDACTED]")
    self.assertEqual(glued_large, "Cookie: [REDACTED]")
    self.assertLess(cpu_glued_l / max(cpu_glued_s, 0.005), 8.0)
    self.assertLess(cpu_glued_l, 2.0)
    self.assertFalse(
        te_mod._is_safe_cookie_diag_compound_parts(
            ["\u00b2\u00b2\u00b2", "code"]
        )
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: sid = FirstCanary in "SecretB" to note'),
        "Cookie: [REDACTED] to note",
    )
    ws_conn_s, cpu_ws_s = _timed_scrub_median_sec(
        scrub_sensitive_text,
        "Cookie: sid = FirstCanary " + ("in " * 250) + '"SecondCanary"',
    )
    ws_conn_l, cpu_ws_l = _timed_scrub_median_sec(
        scrub_sensitive_text,
        "Cookie: sid = FirstCanary " + ("in " * 1000) + '"SecondCanary"',
    )
    self.assertEqual(ws_conn_s, "Cookie: [REDACTED]")
    self.assertEqual(ws_conn_l, "Cookie: [REDACTED]")
    self.assertLess(cpu_ws_l / max(cpu_ws_s, 0.005), 8.0)
    self.assertLess(cpu_ws_l, 2.0)
    pad_590k = "x" * 590000
    eq_tok = chr(92) + '"'
    for raw_in, secret, kept in (
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "ok"
            + eq_tok
            + " ("
            + eq_tok
            + "auth_tok"
            + eq_tok
            + ' note)"}',
            "auth_tok",
            None,
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "Secret0"
            + eq_tok
            + " ("
            + eq_tok
            + "auth_tok"
            + eq_tok
            + ' note)"}',
            "Secret0",
            None,
        ),
        (
            '{"log": "Cookie: '
            + eq_tok
            + "ok"
            + eq_tok
            + " ("
            + eq_tok
            + "auth_tok"
            + eq_tok
            + " note)",
            "auth_tok",
            None,
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: sid=FirstCanary; ("
            + eq_tok
            + "auth_tok"
            + eq_tok
            + ' note)"}',
            "FirstCanary",
            None,
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "ok"
            + eq_tok
            + " (step:"
            + eq_tok
            + "auth_tok"
            + eq_tok
            + ')"}',
            "auth_tok",
            None,
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "ok"
            + eq_tok
            + " ("
            + eq_tok
            + "see docs"
            + eq_tok
            + ')"}',
            None,
            "see docs",
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "ok"
            + eq_tok
            + " ("
            + eq_tok
            + "it's fine"
            + eq_tok
            + ')"}',
            None,
            "it's fine",
        ),
        (
            '{"log": "'
            + pad_590k
            + " Cookie: "
            + eq_tok
            + "ok"
            + eq_tok
            + ' (https://example.com/path)"}',
            None,
            "https://example.com/path",
        ),
    ):
      out_p = scrub_sensitive_text(raw_in)
      if secret is not None:
        self.assertNotIn(secret, out_p)
        self.assertNotIn("auth_tok", out_p)
        self.assertIn("[REDACTED]", out_p)
      if kept is not None:
        self.assertIn(kept, out_p)
    self.assertEqual(
        scrub_sensitive_text('Cookie: "ok" ("auth_tok" note)'),
        'Cookie: "ok" [REDACTED]',
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "Secret0" ("auth_tok" note)'),
        "Cookie: [REDACTED]",
    )
    self.assertEqual(
        scrub_sensitive_text('Cookie: "ok" ("see docs")'),
        'Cookie: "[REDACTED]" ("see docs")',
    )
    sq = "'"
    dq = '"'
    self.assertEqual(
        scrub_sensitive_text(
            f"[{sq}Cookie: sid={dq}FirstCanary{dq}{sq}, {dq}user{sq}s note{dq}]"
        ),
        f"[{sq}Cookie: [REDACTED]{sq}, {dq}user{sq}s note{dq}]",
    )
    self.assertEqual(
        scrub_sensitive_text(
            f"[{sq}Cookie: {dq}CARD_EXPIRED{dq}{sq}, {dq}user{sq}s note{dq}]"
        ),
        f"[{sq}Cookie: {dq}[REDACTED]{dq}{sq}, {dq}user{sq}s note{dq}]",
    )
    self.assertEqual(
        scrub_sensitive_text(
            f"INFO {dq}Cookie: sid={sq}FirstCanary{sq}{dq}, "
            f"{dq}status{dq}: {dq}healthy{dq}"
        ),
        f"INFO {dq}Cookie: [REDACTED]{dq}, {dq}status{dq}: {dq}healthy{dq}",
    )

    # 5. Quoted-lead CPU scaling benchmark (O(N), linear 1x->4x, bounded CPU).
    q_1k = "\n".join(f'Cookie: "q" Zx9KqPLm2v{i};' for i in range(125))
    q_4k = "\n".join(f'Cookie: "q" Zx9KqPLm2v{i};' for i in range(500))
    q_one_line = " ".join(
        f'req{i} Cookie: "q" Zx9KqPLm2v{i};' for i in range(500)
    )
    out_q1k, cpu_q1k = _timed_scrub_median_sec(scrub_sensitive_text, q_1k)
    out_q4k, cpu_q4k = _timed_scrub_median_sec(scrub_sensitive_text, q_4k)
    out_line, cpu_line = _timed_scrub_median_sec(
        scrub_sensitive_text, q_one_line
    )
    self.assertNotIn("Zx9KqPLm2v", out_q1k)
    self.assertNotIn("Zx9KqPLm2v", out_q4k)
    self.assertNotIn("Zx9KqPLm2v", out_line)
    self.assertLess(cpu_q4k, 2.0)
    self.assertLess(cpu_q4k / max(cpu_q1k, 0.005), 6.0)
    self.assertLess(cpu_line, 2.0)
    self.assertEqual(
        len(
            [
                obj
                for obj in vars(te_mod).values()
                if isinstance(obj, contextvars.ContextVar)
            ]
        ),
        5,
    )

  def test_pem_tiny_tail_review_regressions_match_all_paths(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]

    def assert_all_paths(elems: list[str], expected: list[str]) -> None:
      self.assertEqual(scrub_data(elems), expected)
      self.assertEqual(
          json.loads(scrub_text(json.dumps(elems))),
          expected,
      )
      self.assertEqual(scrub_text("\n".join(elems)), "\n".join(expected))
      large = json.loads(scrub_text(json.dumps(padding + elems)))
      self.assertEqual(large[len(padding) :], expected)

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    for tiny_tail, following, expected in (
        (
            "ABC",
            "NotFound\nmake: Error 1",
            ["[REDACTED]", "NotFound\nmake: Error 1"],
        ),
        (
            "404",
            "NotFound\nmake: *** [deploy] Error 1",
            ["[REDACTED]", "NotFound\nmake: *** [deploy] Error 1"],
        ),
        (
            "123",
            "NotFound\n-----END PRIV",
            ["[REDACTED]", "NotFound\n-----END PRIV"],
        ),
    ):
      with self.subTest(tiny_tail=tiny_tail, following=following):
        assert_all_paths([begin, body, tiny_tail, following], expected)

    for label, elems, expected in (
        (
            "blank_lines_before_digit",
            [begin, f"{body}\n\n\n404\nmake: *** Error 1"],
            ["[REDACTED]\n\n\n404\nmake: *** Error 1"],
        ),
        (
            "blank_lines_after_footer",
            [begin, body, "123", "-----END PRIV\n\nmake: Error 1"],
            ["[REDACTED]\n\nmake: Error 1"],
        ),
    ):
      with self.subTest(blank_line_case=label):
        assert_all_paths(elems, expected)

    for label, elem in (
        ("tab_before_newline", f"{body}\t\nmake: x"),
        ("form_feed_before_newline", f"{body}\x0c\nmake: x"),
    ):
      with self.subTest(tail_separator=label):
        assert_all_paths(
            [begin, elem],
            ["[REDACTED]\nmake: x"],
        )

    unicode_digits = "٤٠٤"
    unicode_elems = [begin, body, unicode_digits, "-----END PRIV"]
    self.assertFalse(te_mod._ends_with_pem_digit_tail(unicode_digits))
    self.assertFalse(
        te_mod._is_pem_digit_tail_before_text(unicode_digits, "NotFound")
    )
    assert_all_paths(
        unicode_elems,
        ["[REDACTED]", unicode_digits, "-----END PRIV"],
    )

  def test_pem_round_two_review_regressions(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]

    def assert_all_paths(
        elems: list[str],
        expected: list[str],
        *,
        text_expected: str | None = None,
    ) -> None:
      self.assertEqual(scrub_data(elems), expected)
      self.assertEqual(
          json.loads(scrub_text(json.dumps(elems))),
          expected,
      )
      large = json.loads(scrub_text(json.dumps(padding + elems)))
      self.assertEqual(large[len(padding) :], expected)
      self.assertEqual(
          scrub_text("\n".join(elems)),
          "\n".join(expected) if text_expected is None else text_expected,
      )

    for following in (
        '"Not Found"',
        'File "app.py", line 42',
        'POST "/api/auth" failed',
    ):
      with self.subTest(quoted_following_line=following):
        assert_all_paths(
            [begin, body, "404", following],
            ["[REDACTED]", "404", following],
        )

    closing_quotes = '"""'
    assert_all_paths(
        [begin, body, "123", closing_quotes],
        ["[REDACTED]", closing_quotes],
    )
    for plaintext, expected in (
        (
            f'key = """{begin}\n{body}\n123\n"""\nprint(key)\n',
            'key = """[REDACTED]\n"""\nprint(key)\n',
        ),
        (
            f'KEY="{begin}\n{body}\n123\n";\n',
            'KEY="[REDACTED]\n";\n',
        ),
    ):
      with self.subTest(punctuation_only_closer=plaintext[:4]):
        self.assertEqual(scrub_text(plaintext), expected)

    api_key = "AIzaSyDaGmWKa4JsXZ321098765432109876543"
    complete_pem = f"{begin}\n{body}\n-----END PRIVATE KEY-----"
    for tail, following, text_expected in (
        ("404", api_key, None),
        ("123", complete_pem, "[REDACTED]"),
    ):
      with self.subTest(secret_after_digit_tail=following[:10]):
        assert_all_paths(
            [begin, body, tail, following],
            ["[REDACTED]", "[REDACTED]"],
            text_expected=text_expected,
        )

    footer_like = "-----END PRIV\x85make: Error 1 details"
    elems = [begin, body, "123", footer_like]
    expected_elems = ["[REDACTED]", footer_like]
    self.assertEqual(scrub_data(elems), expected_elems)
    self.assertEqual(
        json.loads(scrub_text(json.dumps(elems))),
        expected_elems,
    )
    self.assertEqual(
        scrub_text("\n".join(elems)),
        "\n".join(expected_elems),
    )

    for sep in ("\r\n", "\r"):
      with self.subTest(separator=repr(sep), layout="single"):
        value = begin + sep + body + sep + sep + "make: *** Error 1"
        expected = "[REDACTED]" + sep + sep + "make: *** Error 1"
        self.assertEqual(scrub_data([value]), [expected])
        self.assertEqual(
            json.loads(scrub_text(json.dumps([value]))),
            [expected],
        )
        self.assertEqual(scrub_text(value), expected)
      with self.subTest(separator=repr(sep), layout="split"):
        elems = [begin, body + sep + sep + "make: *** Error 1"]
        expected_elems = ["[REDACTED]" + sep + sep + "make: *** Error 1"]
        self.assertEqual(scrub_data(elems), expected_elems)
        self.assertEqual(
            json.loads(scrub_text(json.dumps(elems))),
            expected_elems,
        )
        self.assertEqual(
            scrub_text("\n".join(elems)),
            expected_elems[0],
        )

  def test_pem_round_four_review_regressions_match_all_paths(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    direct_prefix = "x" * 525_312

    def assert_all_paths(elems: list[str], expected: list[str]) -> None:
      self.assertEqual(scrub_data(elems), expected)
      self.assertEqual(
          json.loads(scrub_text(json.dumps(elems))),
          expected,
      )
      large_raw = json.dumps(padding + elems)
      self.assertGreater(len(large_raw), 131_072)
      large = json.loads(scrub_text(large_raw))
      self.assertEqual(large[len(padding) :], expected)
      self.assertEqual(scrub_text("\n".join(elems)), "\n".join(expected))

    def assert_direct_paths(follower: str, *, keeps_digit: bool) -> None:
      value = f"{begin}\n{body}\n123\n{follower}"

      def escape_json(value: str) -> str:
        return json.dumps(value)[1:-1]

      unclosed = '{"msg": "' + escape_json(value)
      double = escape_json(escape_json(value)) + r"\",\"ok\":true}"
      large = json.loads(
          scrub_text(json.dumps({"msg": direct_prefix + "\n" + value}))
      )["msg"]
      self.assertEqual("123" in scrub_text(unclosed), keeps_digit)
      self.assertEqual("123" in scrub_text(double), keeps_digit)
      self.assertEqual("123" in large[len(direct_prefix) :], keeps_digit)

    for source, expected in (
        (
            f'KEY="{begin}\n{body}\n123\n"; echo done\n',
            'KEY="[REDACTED]\n"; echo done\n',
        ),
        (
            f'pem = """{begin}\n{body}\n123\n""".strip()\n',
            'pem = """[REDACTED]\n""".strip()\n',
        ),
        (
            f'load_key("{begin}\n{body}\n123\n", strict=True)\n',
            'load_key("[REDACTED]\n", strict=True)\n',
        ),
        (
            f'{{"pem": "{begin}\n{body}\n123\n", "ok": true}}',
            '{"pem": "[REDACTED]\n", "ok": true}',
        ),
        (
            f"load_key({begin}\n{body}\n123\nMIIEabcdefgh)",
            "load_key([REDACTED]\nMIIEabcdefgh)",
        ),
    ):
      with self.subTest(closing_delimiter=source[-24:]):
        assert_all_paths([source], [expected])

    for following in (
        '"; echo done',
        '""".strip()',
        '", strict=True)',
        '", "ok": true}',
        "'; echo done",
        '"""diagnostic',
    ):
      with self.subTest(closing_follower=following):
        assert_all_paths(
            [begin, body, "123", following],
            ["[REDACTED]", following],
        )

    for following in (
        "Not Found",
        "make: *** [deploy] Error 1",
        "make: Error 1",
        '"Not Found"',
        'File "app.py", line 42',
        'POST "/api/auth" failed',
        "[ERROR] connection refused",
        "Error: connection reset",
        'open "/etc/ssl/key.pem": permission denied',
    ):
      with self.subTest(diagnostic_quotes=following):
        assert_all_paths(
            [begin, body, "123", following],
            ["[REDACTED]", "123", following],
        )
        assert_direct_paths(following, keeps_digit=True)

    timestamped_tag = "[2026-12-08 10:00] started"
    assert_all_paths(
        [begin, body, "123", timestamped_tag],
        ["[REDACTED]", timestamped_tag],
    )
    assert_direct_paths(timestamped_tag, keeps_digit=False)

    assert_all_paths(
        [begin, body, "123", 'status="not found"'],
        ["[REDACTED]", 'status="not found"'],
    )

    for following in (
        "NotFound",
        "Test",
        "sigAbc12",
        "SigXyZ12",
        "SigKill",
        "Open",
        "Init",
        "Info",
        "Pass",
        "Warn",
        "Fail",
        "eintr",
        "Eperm",
        "Http404",
        'MIIEabcdefgh"',
        "MIIEabcdefgh)",
        "MIIEabcdefgh,",
        "MIIEabcdefgh;",
        "MIIEabcdefgh}",
        "MIIEabcdefgh</key>",
        'QUJD "x"',
        '"MIIEabcdefgh"',
        "'QUJDREVGR0g='",
        '"MIIEabcdefgh",',
        'abcd=="',
        'ok"',
        'QUJD"; x',
        "MIIEabcdefgh\\",
        '"ok',
        '"abc',
    ):
      with self.subTest(key_like_or_unclosed_quote=following):
        assert_all_paths(
            [begin, body, "123", following],
            ["[REDACTED]", following],
        )
        assert_direct_paths(following, keeps_digit=False)

    for source, expected in (
        (
            f'KEY="{begin}\n{body}\n123\nBBBBcccc"; echo done',
            'KEY="[REDACTED]\nBBBBcccc"; echo done',
        ),
        (
            f'{{"pem": "{begin}\n{body}\n123\nAB", "ok": true}}',
            '{"pem": "[REDACTED]\nAB", "ok": true}',
        ),
    ):
      with self.subTest(key_like_prefix_in_element=source[-24:]):
        assert_all_paths([source], [expected])

    escaped_boundary_secret = r"Not\tghp_abcdefghijklmnopqrstuvwxyzABCDEF"
    assert_all_paths(
        [begin, body, "123", escaped_boundary_secret],
        ["[REDACTED]", r"Not\t[REDACTED]"],
    )

    multiline_follower = "Not Found\nghp_abcdefghijklmnopqrstuvwxyzABCDEF"
    assert_all_paths(
        [begin, body, "123", multiline_follower],
        ["[REDACTED]", "123", "Not Found\n[REDACTED]"],
    )

    assert_all_paths(
        [begin, body, "123", r"\"Not Found\""],
        ["[REDACTED]", r"\"Not Found\""],
    )

    leading_breaks = tuple(
        char + "Not Found" for char in sorted(te_mod._BOUNDARY_LINE_BREAKS)
    ) + ("\r\nNot Found", " \nNot Found", "\n \r\nNot Found")
    for leading_break in leading_breaks:
      with self.subTest(leading_break=repr(leading_break)):
        keeps_digit = leading_break.lstrip(" ").startswith("\n")
        expected = ["[REDACTED]"]
        if keeps_digit:
          expected.append("123")
        expected.append(leading_break)
        assert_all_paths(
            [begin, body, "123", leading_break],
            expected,
        )
        assert_direct_paths(leading_break, keeps_digit=keeps_digit)

    for literal_escape, expected_literal in (
        (
            r"Not Found\rghp_abcdefghijklmnopqrstuvwxyzABCDEF",
            r"Not Found\r[REDACTED]",
        ),
        (r"\nMIIEabcdefgh[MIIEabcdefgh", r"\nMIIEabcdefgh[MIIEabcdefgh"),
        (
            r"\n\nFoundghp_abcdefghijklmnopqrstuvwxyzABCDEF",
            r"\n\nFoundghp_abcdefghijklmnopqrstuvwxyzABCDEF",
        ),
        (r"\n[Not{", r"\n[Not{"),
    ):
      with self.subTest(literal_escape=literal_escape[:16]):
        assert_all_paths(
            [begin, body, "123", literal_escape],
            ["[REDACTED]", expected_literal],
        )
        assert_direct_paths(literal_escape, keeps_digit=False)

    for following in ('["value"]', '{"key": 1}', "[{", "[[", "{}", "[]"):
      with self.subTest(json_looking_follower=following):
        assert_all_paths(
            [begin, body, "123", following],
            ["[REDACTED]", following],
        )

    long_follower = "diagnostic " + ("x" * 4096)
    assert_all_paths(
        [begin, body, "123", long_follower],
        ["[REDACTED]", long_follower],
    )

    jwt = "eyJhbGciOiJIUzI1NiJ9." "eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature"
    complete_pem = f"{begin}\n{body}\n-----END PRIVATE KEY----- trailer"
    for secret in (
        "ghp_1234567890abcdef1234567890abcdef",
        "sk-proj-1234567890abcdef1234567890abcdef",
        "AIzaSyDaGmWKa4JsXZ321-0987654321_098765",
        "ya29.a0AfH6SMC_1234567890-abcdef",
        jwt,
    ):
      with self.subTest(secret_follower=secret[:12]):
        assert_all_paths(
            [begin, body, "123", secret],
            ["[REDACTED]", "[REDACTED]"],
        )

    elems = [begin, body, "123", complete_pem]
    expected = ["[REDACTED]", "[REDACTED] trailer"]
    self.assertEqual(scrub_data(elems), expected)
    self.assertEqual(json.loads(scrub_text(json.dumps(elems))), expected)
    large = json.loads(scrub_text(json.dumps(padding + elems)))
    self.assertEqual(large[len(padding) :], expected)
    self.assertEqual(scrub_text("\n".join(elems)), "[REDACTED] trailer")

    for whitespace in ("\t", "\f", "\u00a0", "\b", "\r"):
      with self.subTest(escaped_whitespace=repr(whitespace)):
        assert_all_paths(
            [begin, body, "123", whitespace],
            ["[REDACTED]", whitespace],
        )

    for follower in ("ok", r"\u0041", '{"status": "ok"}'):
      with self.subTest(ambiguous_follower=follower):
        assert_all_paths(
            [begin, body, "123", follower],
            ["[REDACTED]", follower],
        )

    for follower in (
        r"\", \"status\": \"ok\"}",
        r"\\\"embedded quote",
    ):
      with self.subTest(escaped_quote_follower=follower):
        assert_all_paths(
            [begin, body, "123", follower],
            ["[REDACTED]", follower],
        )

    for secret, scrubbed_secret in (
        ("Bearer abcdefghijklmnop", "Bearer [REDACTED]"),
        (
            "Authorization: Token abcdefghijklmnop",
            "Authorization: [REDACTED] [REDACTED]",
        ),
        ("password: hunter2secret", "password: [REDACTED]"),
        ("token: abcdefghijklmnopqrstuvwxyz012345", "token: [REDACTED]"),
        ("Cookie: session=abcdefghijklmnopqrstuvwxyz", "Cookie: [REDACTED]"),
        (
            "url: https://user:pass@example.com/x",
            "url: https://user:[REDACTED]@example.com/x",
        ),
        ("END PRIVATE KEY-----", "END PRIVATE KEY-----"),
        ("PRIVATE KEY-----", "PRIVATE KEY-----"),
        ("DEK-Info: AES", "DEK-Info: AES"),
        ("DEK: AES", "DEK: AES"),
        ("Proc-Type: 4,ENCRYPTED", "Proc-Type: 4,ENCRYPTED"),
        (
            "Bearer: abcdefghijklmnopqrstuvwx",
            "Bearer: abcdefghijklmnopqrstuvwx",
        ),
        ("AWS AKIAABCDEFGHIJKLMNOP", "AWS AKIAABCDEFGHIJKLMNOP"),
        ("private key ok", "private key ok"),
    ):
      with self.subTest(prefixed_secret_follower=secret[:13]):
        assert_all_paths(
            [begin, body, "123", secret],
            ["[REDACTED]", scrubbed_secret],
        )

  def test_pem_round_four_escaped_fallback_regressions(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    double_escaped = begin + r"\\n" + body + r"\\n123\\n\",\"status\":\"ok\"}"
    expected = r"[REDACTED]\\n\",\"status\":\"ok\"}"
    self.assertEqual(scrub_text(double_escaped), expected)

    prefix = "x" * 525_312

    for whitespace in "\t\f\v\x1c\x1d\x1e\x85\u00a0\u2028\u2029":
      with self.subTest(large_json_whitespace=repr(whitespace)):
        value = f"{prefix}\n{begin}\n{body}\n123\n{whitespace}"
        scrubbed = json.loads(scrub_text(json.dumps({"msg": value})))
        self.assertNotIn("123", scrubbed["msg"])
        self.assertNotIn(body, scrubbed["msg"])

    large_escaped_secret = (
        f"{prefix}\n{begin}\n{body}\n123\n"
        r"Not\tghp_abcdefghijklmnopqrstuvwxyzABCDEF"
    )
    scrubbed_large = json.loads(
        scrub_text(json.dumps({"msg": large_escaped_secret}))
    )["msg"]
    self.assertNotIn("123", scrubbed_large)
    self.assertNotIn(body, scrubbed_large)

    for escape in (
        r"\t",
        r"\f",
        r"\u00a0",
        r"\b",
        r"\r",
        r"\u0041",
        r"\\t",
        r"\\u00a0",
        r"\u 00a",
        r"\u+00a",
        r"\u0_0a",
    ):
      with self.subTest(unclosed_json_escape=escape):
        unclosed = '{"msg": "' + begin + r"\n" + body + r"\n123\n" + escape
        expected_unclosed = '{"msg": "[REDACTED]' + r"\n" + escape
        self.assertEqual(scrub_text(unclosed), expected_unclosed)

    unclosed_secret = (
        '{"msg": "'
        + begin
        + r"\n"
        + body
        + r"\n123\nNot\tghp_abcdefghijklmnopqrstuvwxyzABCDEF"
    )
    self.assertNotIn("123", scrub_text(unclosed_secret))

    for quote_tail, keeps_digit in (
        (r"\"Not Found\"", True),
        (r"\"ok", False),
        (r"\"abc", False),
    ):
      with self.subTest(unclosed_escaped_quote=quote_tail):
        unclosed = '{"msg": "' + begin + r"\n" + body + r"\n123\n" + quote_tail
        self.assertEqual("123" in scrub_text(unclosed), keeps_digit)

  def test_pem_round_five_review_regressions_match_all_paths(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    secret = "ghp_abcdefghijklmnopqrstuvwxyzABCDEF"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    object_padding = "x" * 140_000
    direct_prefix = "x" * 525_312

    def escape_json(value: str) -> str:
      return json.dumps(value)[1:-1]

    def all_path_outputs(followers: list[str]) -> dict[str, str]:
      elems = [begin, body, "123", *followers]
      value = "\n".join(elems)
      large_arr = json.loads(scrub_text(json.dumps(padding + elems)))
      large_obj = json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"]
      unclosed = scrub_text('{"msg": "' + escape_json(value))
      double = scrub_text(escape_json(escape_json(value)) + r"\",\"ok\":true}")
      return {
          "data": "\n".join(scrub_data(elems)),
          "small_arr": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
          "large_arr": "\n".join(large_arr[len(padding) :]),
          "plain": scrub_text(value),
          "small_obj": json.loads(scrub_text(json.dumps({"msg": value})))[
              "msg"
          ],
          "large_obj": large_obj,
          "unclosed": unclosed,
          "double": double,
      }

    def assert_digit_redacted(followers: list[str]) -> None:
      for path, output in all_path_outputs(followers).items():
        with self.subTest(path=path, followers=repr(followers)[:60]):
          self.assertNotIn("123", output)
          self.assertNotIn(body, output)

    def assert_digit_kept(follower: str) -> None:
      for path, output in all_path_outputs([follower]).items():
        with self.subTest(path=path, follower=follower):
          self.assertIn("123", output)
          self.assertNotIn(body, output)

    for boundary_escape in (
        rf"\fNot Found\f{secret}",
        rf"\u000aNot Found\u000a{secret}",
        rf"\\fNot Found\\f{secret}",
        rf"\\u000aNot Found\\u000a{secret}",
    ):
      assert_digit_redacted([boundary_escape])

    for literal_break in (r"\nNot Found", r"\rNot Found", r"\\nNot Found"):
      assert_digit_redacted([literal_break])

    for whitespace_followers in (
        ["\t\nNot Found"],
        ["\u00a0\nNot Found"],
        ["\t", "Not Found"],
        ["\u00a0", "Not Found"],
        ["\f", "Not Found"],
        ["\v", "Not Found"],
        [r"\t", "Not Found"],
        [r"\u00a0", "Not Found"],
        [("\n" * 4096) + "Not Found"],
        [("\n" * 4097) + "Not Found"],
    ):
      assert_digit_redacted(whitespace_followers)

    for container_follower in (
        'Error: payload {\n"password": "secret"\n}',
        'make: config {\n"token": "secret"\n}',
    ):
      assert_digit_redacted([container_follower])

    for quote_follower in (
        'AB "; echo "done"',
        'AB ", "next")',
        '"or "x" or "y"',
        'Not Found"',
    ):
      assert_digit_redacted([quote_follower])

    for diagnostic in (
        "Not Found",
        '"Not Found"',
        "make: *** [deploy] Error 1",
        'File "app.py", line 42',
        "[ERROR] connection refused",
        'POST "/api/auth" failed',
    ):
      assert_digit_kept(diagnostic)

    for direct_follower, keeps_digit in (
        (rf"\fNot Found\f{secret}", False),
        (r"\nNot Found", False),
        ('Error: payload {\n"password": "secret"\n}', False),
        ('AB "; echo "done"', False),
        ("Not Found", True),
    ):
      direct_value = "\n".join([begin, body, "123", direct_follower])
      direct_output = json.loads(
          scrub_text(json.dumps({"msg": direct_prefix + "\n" + direct_value}))
      )["msg"]
      self.assertEqual("123" in direct_output, keeps_digit)
      self.assertNotIn(body, direct_output)

    for ascii_blank_followers in (
        ["", "Not Found"],
        ["   ", "Not Found"],
        ["\nNot Found"],
    ):
      for output in all_path_outputs(ascii_blank_followers).values():
        self.assertIn("123", output)

    for split_escape in (
        rf"Not Found\n{secret}",
        rf"Not Found\r{secret}",
        rf"Not Found\\n{secret}",
    ):
      assert_digit_redacted([split_escape])

    safe_peek = [
        begin,
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
        "HTTP200",
        " " * 5000,
        "Zm9vYmFyYmF6cXV4cXV1eHh5eg+/abc",
        "tail text",
    ]
    self.assertEqual(scrub_data(safe_peek), ["[REDACTED]", "tail text"])

    observed_lengths: list[int] = []
    bounded_follower = te_mod._bounded_pem_follower_from_strings

    def record_bounded_input(
        items: list[str], idx: int, **kwargs: object
    ) -> str | None:
      observed_lengths.extend(len(item) for item in items)
      return bounded_follower(items, idx, **kwargs)

    repeated_tail = "\n".join([begin, body, "123", "Not Found", "x" * 10_000])
    with mock.patch.object(
        te_mod,
        "_bounded_pem_follower_from_strings",
        side_effect=record_bounded_input,
    ):
      te_mod._scan_pem_truncated_tail_offset(repeated_tail, len(begin))
    self.assertTrue(observed_lengths)
    self.assertLessEqual(
        max(observed_lengths), te_mod._MAX_PEM_FOLLOWER_LINE_CHARS + 2
    )

    assert_digit_kept("\nNot Found" + " ab" * 1000)
    assert_digit_redacted(["\nNot Found" + " ab" * 1400])

    for boundary in ("\f", "\x1c", "\u2028"):
      assert_digit_redacted([f"Not Found{boundary}{secret}"])

    for output in all_path_outputs(["\n", "Not Found"]).values():
      self.assertIn("123", output)
      self.assertNotIn(body, output)
    for output in all_path_outputs(["\r\n", "\n\n", "Not Found"]).values():
      self.assertNotIn("123", output)
      self.assertNotIn(body, output)

    split_line_elems = [begin, body, "123\nError", ": details"]
    split_line_expected = ["[REDACTED]\nError", ": details"]
    self.assertEqual(scrub_data(split_line_elems), split_line_expected)
    self.assertEqual(
        json.loads(scrub_text(json.dumps(split_line_elems))),
        split_line_expected,
    )
    split_line_large = json.loads(
        scrub_text(json.dumps(padding + split_line_elems))
    )
    self.assertEqual(split_line_large[len(padding) :], split_line_expected)
    self.assertEqual(
        scrub_text("\n".join(split_line_elems)),
        "\n".join(split_line_expected),
    )

  def test_pem_round_six_review_regressions_match_all_paths(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    object_padding = "x" * 140_000
    direct_padding = "x" * 525_312

    def escape_json(value: str) -> str:
      return json.dumps(value)[1:-1]

    def all_path_outputs(elems: list[str]) -> dict[str, str]:
      value = "\n".join(elems)
      large_arr = json.loads(scrub_text(json.dumps(padding + elems)))
      escaped_raw = escape_json(json.dumps(padding + elems))
      escaped_arr = json.loads(json.loads('"' + scrub_text(escaped_raw) + '"'))
      large_obj = json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"]
      return {
          "data": "\n".join(scrub_data(elems)),
          "small_arr": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
          "large_arr": "\n".join(large_arr[len(padding) :]),
          "escaped_large_arr": "\n".join(escaped_arr[len(padding) :]),
          "plain": scrub_text(value),
          "small_obj": json.loads(scrub_text(json.dumps({"msg": value})))[
              "msg"
          ],
          "large_obj": large_obj,
          "direct_525k": scrub_text(direct_padding + "\n" + value),
          "unclosed": scrub_text('{"msg": "' + escape_json(value)),
          "double": scrub_text(
              escape_json(escape_json(value)) + r"\",\"ok\":true}"
          ),
      }

    def assert_digit_redacted(elems: list[str]) -> None:
      outputs = all_path_outputs(elems)
      allowed_body_count = sum(elem.count(body) for elem in elems[3:])
      self.assertEqual(len(outputs), 10)
      for path, output in outputs.items():
        with self.subTest(path=path, elems=repr(elems)[:70]):
          self.assertNotIn("123", output)
          self.assertLessEqual(output.count(body), allowed_body_count)

    def assert_digit_kept(follower: str) -> None:
      outputs = all_path_outputs([begin, body, "123", follower])
      self.assertEqual(len(outputs), 10)
      for path, output in outputs.items():
        with self.subTest(path=path, follower=follower):
          self.assertIn("123", output)
          self.assertNotIn(body, output)

    for follower in (
        "Error: password:\nhunter2secret",
        "Error: Authorization:\nBearer abcdefghijklmnop",
        "Error: token=\nabcdefghijklmnop",
        "Error: password:",
        "Error: ghp_short",
        "Error: Basic\ndXNlcjpwYXNz",
        "[INFO] Basic\ndXNlcjpwYXNz",
        'AB "; echo "hi\nnext"',
        "Error: MIIEOWIBAAKCAQ=",
    ):
      assert_digit_redacted([begin, body, "123", follower])

    for follower in (
        "\n" + "Not Found" + (" " * 4087) + "\nmore",
        ("\n" * 4088) + "Not Found\nmore",
    ):
      assert_digit_redacted([begin, body, "123", follower])

    assert_digit_redacted([begin, body, "123\n" + ("\n" * 4088), "Not Found"])

    for follower, digit_kept in (
        ("[user:hunter2] failed", False),
        ('open "/x/pass=abc": denied', False),
        ("[user=hunter2] failed", False),
        ("[api_key:abcdefghijklmnop] failed", False),
        ("[Token] denied", False),
        ("[10:32:01 worker/3] delayed", False),
        ('open "/x/user:hunter2": denied', False),
        ('open "/x/token=abcdefghijklmnop": denied', False),
        ('open "/x/Basic": denied', False),
        ('open "/etc/app.conf": permission denied', True),
    ):
      if digit_kept:
        assert_digit_kept(follower)
      else:
        assert_digit_redacted([begin, body, "123", follower])

    for diagnostic in (
        "Not Found",
        '"Not Found"',
        "make: *** [deploy] Error 1",
        'File "app.py", line 42',
        "[ERROR] connection refused",
        "[INFO] retry scheduled",
        'POST "/api/auth" failed',
        "Error: connection refused",
        'open "/etc/app.conf": permission denied',
    ):
      assert_digit_kept(diagnostic)

    long_follower = "A" * 65_536
    scan_fallback = te_mod._scan_pem_fallback_line
    with mock.patch.object(
        te_mod, "_scan_pem_fallback_line", wraps=scan_fallback
    ) as bounded_scan:
      follower = te_mod._bounded_pem_fallback_follower(
          long_follower, 0, escape_depth=0
      )
    self.assertIsNone(follower)
    self.assertEqual(
        bounded_scan.call_args.kwargs["stop"],
        te_mod._MAX_PEM_FOLLOWER_LINE_CHARS + 2,
    )

  def test_pem_boundary_kv_operator_and_unicode_fallback_path_parity(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQ"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    object_padding = "x" * 140_000
    direct_padding = "x" * 525_312

    def escape_json(value: str) -> str:
      return json.dumps(value)[1:-1]

    def all_path_outputs(elems: list[str]) -> dict[str, str]:
      value = "\n".join(elems)
      large_arr = json.loads(scrub_text(json.dumps(padding + elems)))
      escaped_raw = escape_json(json.dumps(padding + elems))
      escaped_arr = json.loads(json.loads('"' + scrub_text(escaped_raw) + '"'))
      large_obj = json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"]
      large_member = json.loads(
          scrub_text(json.dumps({"msg": direct_padding + "\n" + value}))
      )["msg"]
      return {
          "data": "\n".join(scrub_data(elems)),
          "small_arr": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
          "large_arr": "\n".join(large_arr[len(padding) :]),
          "escaped_large_arr": "\n".join(escaped_arr[len(padding) :]),
          "plain": scrub_text(value),
          "small_obj": json.loads(scrub_text(json.dumps({"msg": value})))[
              "msg"
          ],
          "large_obj": large_obj,
          "direct_525k": scrub_text(direct_padding + "\n" + value),
          "large_member_525k": large_member,
          "unclosed": scrub_text('{"msg": "' + escape_json(value)),
          "double": scrub_text(
              escape_json(escape_json(value)) + r"\",\"ok\":true}"
          ),
      }

    def assert_digit(elems: list[str], *, visible: bool) -> None:
      outputs = all_path_outputs(elems)
      self.assertEqual(len(outputs), 11)
      for path, output in outputs.items():
        with self.subTest(path=path, elems=repr(elems)[:70]):
          self.assertEqual("404" in output, visible)
          self.assertNotIn(body, output)

    assert_digit(
        [begin, body, "404\n" + ("\n" * 2044) + "Not Found"],
        visible=True,
    )
    exact_limit = "Not Found" + (" " * 4087)
    assert_digit([begin, body, "404", exact_limit, "more"], visible=True)
    assert_digit(
        [f"{begin}\n{body}\n404", exact_limit],
        visible=True,
    )

    for follower in (
        "Error: password is\nhunter2secret",
        "Error: credentials are\nhunter2secret",
        'AB " && echo "hi\nnext"',
        'AB " || echo "hi\nnext"',
        'AB " | echo "hi\nnext"',
        'AB ", echo "hi\nnext"',
        'AB " + echo "hi\nnext"',
        'AB """ + """hi\nnext"""',
        "make: *** [sk-x] Error 1",
        "make: *** [ghp_x] Error 1",
    ):
      assert_digit([begin, body, "404", follower], visible=False)

    surrogate_follower = "Not Found" + (" " * 4086) + "\U0001f600"
    assert_digit(
        [begin, body, "404", surrogate_follower],
        visible=True,
    )
    self.assertEqual(
        te_mod._decode_one_json_escape_level(r"\ud83d\ude00"),
        "\U0001f600",
    )

    unicode_blank_value = "\n".join([begin, body, "404", "\u00a0", "Not Found"])
    oversized_payload = json.dumps(
        {"msg": direct_padding + "\n" + unicode_blank_value}
    )
    oversized_output = json.loads(scrub_text(oversized_payload))["msg"]
    self.assertNotIn("404", oversized_output)
    self.assertNotIn(body, oversized_output)
    self.assertIn("Not Found", oversized_output)
    self.assertIn(direct_padding, oversized_output)

    for diagnostic in (
        "Not Found",
        '"Not Found"',
        "make: *** [deploy] Error 1",
        'File "app.py", line 42',
        "[ERROR] connection refused",
        'POST "/api/auth" failed',
        "Error: connection refused",
    ):
      assert_digit([begin, body, "404", diagnostic], visible=True)

  def test_pem_oversized_unicode_quotes_and_tail_eol_path_parity(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    object_padding = "x" * 140_000
    direct_padding = "x" * 525_312

    def escape_json(value: str) -> str:
      return json.dumps(value)[1:-1]

    def all_path_outputs(elems: list[str]) -> dict[str, str]:
      value = "\n".join(elems)
      large_arr = json.loads(scrub_text(json.dumps(padding + elems)))
      escaped_raw = escape_json(json.dumps(padding + elems))
      escaped_arr = json.loads(json.loads('"' + scrub_text(escaped_raw) + '"'))
      large_obj = json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"]
      large_member = json.loads(
          scrub_text(json.dumps({"msg": direct_padding + "\n" + value}))
      )["msg"]
      return {
          "data": "\n".join(scrub_data(elems)),
          "small_arr": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
          "large_arr": "\n".join(large_arr[len(padding) :]),
          "escaped_large_arr": "\n".join(escaped_arr[len(padding) :]),
          "plain": scrub_text(value),
          "small_obj": json.loads(scrub_text(json.dumps({"msg": value})))[
              "msg"
          ],
          "large_obj": large_obj,
          "direct_525k": scrub_text(direct_padding + "\n" + value),
          "large_member_525k": large_member,
          "unclosed": scrub_text('{"msg": "' + escape_json(value)),
          "double": scrub_text(
              escape_json(escape_json(value)) + r"\",\"ok\":true}"
          ),
      }

    def assert_digit(elems: list[str], *, visible: bool) -> None:
      outputs = all_path_outputs(elems)
      self.assertEqual(len(outputs), 11)
      for path, output in outputs.items():
        with self.subTest(path=path, elems=repr(elems)[:80]):
          self.assertEqual("404" in output, visible)
          self.assertNotIn(body, output)

    for header_space in ("\u00a0", "\u2003"):
      assert_digit(
          [
              f"-----BEGIN{header_space}PRIVATE KEY-----",
              body,
              "404",
              header_space,
              "Not Found",
          ],
          visible=False,
      )
      for header in (
          f"-----BEGIN{header_space}RSA{header_space}PRIVATE KEY-----",
          f"-----BEGIN RSA{header_space}PRIVATE KEY-----",
          f"-----BEGIN PRIVATE{header_space}KEY-----",
      ):
        assert_digit(
            [header, body, "404", header_space, "Not Found"],
            visible=False,
        )

    odd_escape = r"-----BEGIN\u00a0RSA\u2003PRIVATE KEY-----"
    self.assertEqual(
        te_mod._normalize_pem_header_unicode_spaces(odd_escape),
        "-----BEGIN RSA PRIVATE KEY-----",
    )
    even_escape = r"-----BEGIN\\u00a0RSA PRIVATE KEY-----"
    self.assertEqual(
        te_mod._normalize_pem_header_unicode_spaces(even_escape), even_escape
    )

    exact_limit = "Not Found" + (" " * 4087)
    assert_digit([begin, body, "404\n", exact_limit], visible=False)
    assert_digit([f"{begin}\n{body}\n404\n", exact_limit], visible=False)

    for follower in (
        "password is\nhunter2secret",
        "credentials are\ntopsecret123",
        '"password is"\nhunter2secret',
        "Error: password\u00a0is\nhunter2secret",
        'AB "), print("hi\nnext"',
        'AB " or "hi',
        "Error: Authorization\nBearer abcdefghijklmnop",
        "Error: X-Api-Key\nabcdefghijklmnop",
        "Error: MIIEOWIBAAKCAQ",
    ):
      assert_digit([begin, body, "404", follower], visible=False)

    surrogate_follower = (
        "Not Found " + ("\U0001f600" * 2048) + "  Bearer SUPERSECRETTOKEN"
    )
    assert_digit([begin, body, "404", surrogate_follower], visible=False)
    assert_digit(
        [begin, body, "404", 'File "app.py", line 42, in "main"'],
        visible=True,
    )

    benign = (
        direct_padding
        + "\nhello\u00a0world\n"
        + "Note: keys start with -----BEGIN and end cleanly.\nNot Found"
    )
    benign_output = json.loads(scrub_text(json.dumps({"msg": benign})))["msg"]
    self.assertIn(direct_padding, benign_output)
    self.assertIn("Not Found", benign_output)

  def test_pem_complete_headers_surrogates_quotes_and_eol_path_parity(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_data = te_mod.scrub_sensitive_data
    scrub_text = te_mod.scrub_sensitive_text
    begin = "-----BEGIN PRIVATE KEY-----"
    end = "-----END PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    padding = ["safe log row " + ("x" * 200) for _ in range(700)]
    object_padding = "x" * 140_000
    direct_padding = "x" * 525_312

    def escape_json(value: str, *, ensure_ascii: bool = True) -> str:
      return json.dumps(value, ensure_ascii=ensure_ascii)[1:-1]

    def all_path_outputs(elems: list[str]) -> dict[str, str]:
      value = "\n".join(elems)
      large_arr = json.loads(scrub_text(json.dumps(padding + elems)))
      escaped_raw = escape_json(json.dumps(padding + elems))
      escaped_arr = json.loads(json.loads('"' + scrub_text(escaped_raw) + '"'))
      small_utf8 = json.loads(scrub_text(json.dumps(elems, ensure_ascii=False)))
      large_obj = json.loads(
          scrub_text(json.dumps({"pad": object_padding, "msg": value}))
      )["msg"]
      large_member_ascii = json.loads(
          scrub_text(json.dumps({"msg": direct_padding + "\n" + value}))
      )["msg"]
      large_member_utf8 = json.loads(
          scrub_text(
              json.dumps(
                  {"msg": direct_padding + "\n" + value},
                  ensure_ascii=False,
              )
          )
      )["msg"]
      return {
          "data": "\n".join(scrub_data(elems)),
          "small_arr": "\n".join(json.loads(scrub_text(json.dumps(elems)))),
          "small_arr_utf8": "\n".join(small_utf8),
          "large_arr": "\n".join(large_arr[len(padding) :]),
          "escaped_large_arr": "\n".join(escaped_arr[len(padding) :]),
          "plain": scrub_text(value),
          "small_obj": json.loads(scrub_text(json.dumps({"msg": value})))[
              "msg"
          ],
          "large_obj": large_obj,
          "direct_525k": scrub_text(direct_padding + "\n" + value),
          "large_member_525k": large_member_ascii,
          "large_member_525k_utf8": large_member_utf8,
          "unclosed": scrub_text('{"msg": "' + escape_json(value)),
          "double": scrub_text(
              escape_json(escape_json(value)) + r"\",\"ok\":true}"
          ),
      }

    def assert_digit(elems: list[str], *, visible: bool) -> None:
      outputs = all_path_outputs(elems)
      self.assertEqual(len(outputs), 13)
      for path, output in outputs.items():
        with self.subTest(path=path, elems=repr(elems)[:80]):
          self.assertEqual("404" in output, visible)
          self.assertNotIn(body, output)

    for follower in (
        'AB "+x+" ok\nnext',
        'AB "&&echo" hi\nnext',
        'AB "||echo" hi\nnext',
        'AB "|cat" hi\nnext',
        "AB '+x+' ok\nnext",
        "AB ` + suffix\nnext",
        'Status "password"\u00a0is\nhunter2secret',
        'Error: "password"\u00a0is\nhunter2secret',
        "Error: 'password'\u00a0is\nhunter2secret",
        'Error: "secrets"\u00a0are\ntopsecret123',
        "Error: Password\nhunter2secret",
        "Error: Cookie\nsession=abcdefgh1234",
    ):
      assert_digit([begin, body, "404", follower], visible=False)

    assert_digit(
        [begin, body, "404", 'File "app.py", line 42, in "main"'],
        visible=True,
    )
    for header in (
        "-----BEGIN PRIVATE  KEY-----",
        "-----BEGIN PRIVATE\u00a0\u00a0KEY-----",
    ):
      assert_digit([header, body, "404", "Not Found"], visible=True)

    for line_sep in ("\u2028", "\u2029"):
      assert_digit(
          [begin, body, "404" + line_sep, "Not Found"],
          visible=True,
      )
    assert_digit(
        [begin, body, "404\r", "Not Found" + (" " * 4087)],
        visible=False,
    )

    safe = "SAFE_LOG_MUST_SURVIVE"
    second_body = "MIIE2_BODY_SECRET"
    safe_outputs = all_path_outputs(
        [
            begin,
            body,
            safe,
            "-----BEGIN\u00a0PRIVATE KEY-----",
            second_body,
            end,
        ]
    )
    for path in ("data", "small_arr", "large_arr", "escaped_large_arr"):
      output = safe_outputs[path]
      self.assertIn(safe, output)
      self.assertNotIn(body, output)
      self.assertNotIn(second_body, output)

    complete_blocks = (
        f"{begin}\n# comment\n{body}\n-----END\u00a0PRIVATE KEY-----",
        (
            f"{begin}\n{body}\n404\nNot Found\n"
            "SECOND_SECRET_KEY_BODY\n-----END\u00a0PRIVATE KEY-----"
        ),
    )
    for complete in complete_blocks:
      for ensure_ascii in (True, False):
        payload = json.dumps(
            {"msg": direct_padding + "\n" + complete},
            ensure_ascii=ensure_ascii,
        )
        output = json.loads(scrub_text(payload))["msg"]
        with self.subTest(complete=complete[:40], ensure_ascii=ensure_ascii):
          self.assertEqual(output[len(direct_padding) :], "\n[REDACTED]")

    for payload in (
        "pass\U000e0001word: hunter2secret",
        f"-----BEGIN\U000e0001 PRIVATE KEY-----\n{body}",
    ):
      for ensure_ascii in (True, False):
        raw = json.dumps(
            {"msg": direct_padding + "\n" + payload},
            ensure_ascii=ensure_ascii,
        )
        output = json.loads(scrub_text(raw))["msg"]
        with self.subTest(payload=payload[:20], ensure_ascii=ensure_ascii):
          self.assertNotIn("hunter2secret", output)
          self.assertNotIn(body, output)

    self.assertTrue(
        te_mod._has_disallowed_fallback_escapes(r"\u\ud83d\ude000026")
    )
    for label in (
        "Password",
        "Secret",
        "Passphrase",
        "Cookie",
        "Set-Cookie",
        "Api-Key",
    ):
      self.assertFalse(
          te_mod._is_strict_pem_diagnostic_follower(f"Error: {label}")
      )

    odd_header = (
        r"-----BEGIN\\\u00a0PRIVATE KEY-----\n"
        r"MIIEvQSecretTail99\n-----END PRIVATE KEY-----"
    )
    self.assertEqual(
        te_mod._scrub_complete_pem_blocks(odd_header), "[REDACTED]"
    )
    literal_header = r"-----BEGIN\\u00a0RSA PRIVATE KEY-----"
    literal_doc = f"Note: regex {literal_header} is literal"
    self.assertEqual(scrub_text(literal_doc), literal_doc)

  def test_pem_cr_boundary_uses_matching_escape_depth_on_all_paths(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    elems = [
        "-----BEGIN PRIVATE KEY-----",
        "MIIEOWIBAAKCAQEA",
        "404",
        "",
        "\r\nNot Found",
    ]
    outputs = _pem_all_path_outputs(te_mod, elems)
    self.assertEqual(len(outputs), 13)
    for path, output in outputs.items():
      with self.subTest(path=path):
        self.assertNotIn("404", output)
        self.assertNotIn("MIIEOWIBAAKCAQEA", output)

  def test_pem_mixed_depth_cr_boundary_redacts_digit_on_all_paths(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    repros = (
        "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQEA\\n"
        "MIIEOWIBAAKCAQEA\n404\u2028\n\r\nNot Found",
        "-----BEGIN PRIVATE KEY-----\\nMIIEOWIBAAKCAQEA\\n"
        "404\u2028\n\\n\r\nNot Found",
        "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQEA\n"
        "404\u2028\n\n\r\nNot Found",
    )
    for repro in repros:
      outputs = _raw_text_path_outputs(te_mod, repro)
      self.assertEqual(len(outputs), 7)
      for path, output in outputs.items():
        with self.subTest(repro=repr(repro), path=path):
          self.assertNotIn("404", output)
          self.assertNotIn("MIIEOWIBAAKCAQEA", output)

  def test_pem_unicode_separator_quote_tail_redacts_digit_on_all_paths(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    followers = (
        'Error: failed "ok" DEK-Info: AES-128-CBC',
        'Not Found"unbalanced',
    )
    for follower in followers:
      repro = f"{begin}\n{body}\n404\u2028{follower}"
      outputs = _raw_text_path_outputs(te_mod, repro)
      self.assertEqual(len(outputs), 7)
      for path, output in outputs.items():
        with self.subTest(follower=follower, path=path):
          self.assertNotIn("404", output)
          self.assertNotIn(body, output)
          self.assertIn(follower, output)

  def test_pem_unicode_separator_quoted_follower_list_path_parity(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    for separator in ("\u2028", "\u2029"):
      for follower in (
          'File "app.py", line 42',
          'open "app.py": failed',
          'Error: "ok" failed',
      ):
        value = f"{begin}\n{body}\n404{separator}{follower}"
        expected = f"[REDACTED]{separator}{follower}"
        escaped_array = json.dumps(json.dumps([value]))[1:-1]
        outputs = {
            "text": te_mod.scrub_sensitive_text(value),
            "data_list": te_mod.scrub_sensitive_data([value])[0],
            "json_array": json.loads(
                te_mod.scrub_sensitive_text(json.dumps([value]))
            )[0],
            "escaped_json_array": json.loads(
                json.loads(
                    '"' + te_mod.scrub_sensitive_text(escaped_array) + '"'
                )
            )[0],
        }
        for path, output in outputs.items():
          with self.subTest(
              separator=repr(separator), follower=follower, path=path
          ):
            self.assertEqual(output, expected)
            self.assertNotIn("404", output)
            self.assertNotIn(body, output)

      plain_value = f"{begin}\n{body}\n404{separator}Not Found"
      plain_expected = f"[REDACTED]\n404{separator}Not Found"
      self.assertEqual(te_mod.scrub_sensitive_text(plain_value), plain_expected)
      self.assertEqual(
          te_mod.scrub_sensitive_data([plain_value]), [plain_expected]
      )

  def test_pem_unicode_separator_inherits_block_depth_on_all_paths(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    for separator in ("\u2028", "\u2029"):
      outputs = _pem_all_path_outputs(
          te_mod, [begin, body, "404" + separator + "Not Found", "more"]
      )
      self.assertEqual(len(outputs), 13)
      for path, output in outputs.items():
        with self.subTest(separator=repr(separator), path=path):
          self.assertIn("404", output)
          self.assertNotIn(body, output)

      malformed = (
          '{"a": "-----BEGIN PRIVATE KEY-----\\n'
          "MIIEOWIBAAKCAQEA\\n404" + separator + 'Error: "ok" failed'
      )
      self.assertEqual(
          te_mod.scrub_sensitive_text(malformed),
          '{"a": "[REDACTED]' + separator + 'Error: "ok" failed',
      )

      all_literal_quote_boundary_cases = {
          "depth_1_all_literal_separators": (
              '{"a": "',
              'Error: "ok" failed',
          ),
          "depth_2_all_literal_separators": (
              r"{\"a\": \"",
              r"Error: \"ok\" failed",
          ),
      }
      for case_name, (
          prefix,
          follower,
      ) in all_literal_quote_boundary_cases.items():
        all_literal = separator.join((prefix + begin, body, "404", follower))
        expected = prefix + "[REDACTED]" + separator + follower
        with self.subTest(case=case_name, separator=repr(separator)):
          self.assertEqual(te_mod.scrub_sensitive_text(all_literal), expected)

    for depth in (1, 2):
      self.assertEqual(
          te_mod._escaped_pem_line_break_depth(
              "404\u2028", 4, block_escape_depth=depth
          ),
          depth,
      )

  def test_pem_sequence_preserves_unrelated_orphan_footer_spacing(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    orphan = "doc: -----END\u00a0PRIVATE KEY-----"
    elems = [
        "-----BEGIN PRIVATE KEY-----",
        "MIIEOWIBAAKCAQEA",
        "-----END PRIVATE KEY-----",
        orphan,
    ]
    expected = ["[REDACTED]", orphan]
    self.assertEqual(te_mod.scrub_sensitive_data(elems), expected)
    self.assertEqual(
        json.loads(te_mod.scrub_sensitive_text(json.dumps(elems))), expected
    )
    self.assertEqual(
        te_mod.scrub_sensitive_text("\n".join(elems)), "\n".join(expected)
    )

  def test_pem_diagnostic_followers_reject_controls_on_all_paths(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    for follower in (
        "Error: Be\u200barer S3CR3TTOKEN",
        "Not Found\x00",
        "Error: Be\tarer S3CR3TTOKEN",
        "Not Found\tnow",
    ):
      outputs = _pem_all_path_outputs(te_mod, [begin, body, "404", follower])
      self.assertEqual(len(outputs), 13)
      for path, output in outputs.items():
        with self.subTest(follower=repr(follower), path=path):
          self.assertNotIn("404", output)
          self.assertNotIn(body, output)

  def test_pem_nested_escapes_unicode_categories_and_header_depth_parity(
      self,
  ) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_text = te_mod.scrub_sensitive_text
    direct_padding = "x" * 525_312
    nested_html = (
        '{"msg": "'
        + direct_padding
        + " note "
        + ("\\" * 3)
        + "u003cscript"
        + ("\\" * 3)
        + "u003e tail"
        + '"}'
    )
    self.assertEqual(scrub_text(nested_html), '{"msg": "[REDACTED]"}')

    for codepoint in (0xE0100, 0xF0000, 0x2FFFF):
      char = chr(codepoint)
      category = unicodedata.category(char)
      self.assertNotIn(category[0], "LNPS")
      for ensure_ascii in (True, False):
        payload = json.dumps(
            {"msg": direct_padding + "\npass" + char + "word: hunter2secret"},
            ensure_ascii=ensure_ascii,
        )
        with self.subTest(codepoint=hex(codepoint), ensure_ascii=ensure_ascii):
          output = json.loads(scrub_text(payload))["msg"]
          self.assertEqual(output, "[REDACTED]")

    emoji_pair = json.dumps("\U0001f600")[1:-1]
    self.assertFalse(te_mod._has_disallowed_fallback_escapes(emoji_pair))

    literal_doc = (
        r"Note: regex -----BEGIN\\u00a0RSA PRIVATE KEY----- is literal; "
        r"sep is \\n here"
    )
    self.assertEqual(scrub_text(literal_doc), literal_doc)
    nested_block = (
        r"-----BEGIN\\u00a0PRIVATE KEY-----\\n"
        r"MIIEvQSecretTail99\\n-----END PRIVATE KEY-----"
    )
    self.assertEqual(scrub_text(nested_block), "[REDACTED]")

    begin = "-----BEGIN PRIVATE KEY-----"
    body = "MIIEOWIBAAKCAQEA"
    for digit_line in (
        "12\u2028" + r"\\nError: x",
        "12\u2029" + r"\\nError: x",
        "12\u2028\r\nNot Found",
        "12\u2029\r\nNot Found",
    ):
      value = "\n".join((begin, body, digit_line))
      outputs = (
          "\n".join(te_mod.scrub_sensitive_data([begin, body, digit_line])),
          scrub_text(value),
          json.loads(scrub_text(json.dumps({"msg": value})))["msg"],
      )
      for output in outputs:
        with self.subTest(digit_line=repr(digit_line), output=output):
          self.assertNotIn("12", output)
          self.assertNotIn(body, output)

  def test_non_ascii_kv_precheck_scales_linearly(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    payload = '{"msg": "\u00e9' + (" " * 600_000) + r'\u0026x"}'
    output, elapsed = _timed_scrub_median_sec(
        te_mod.scrub_sensitive_text, payload, trials=2
    )
    self.assertEqual(output, payload.replace(r"\u0026", "&"))
    self.assertLess(elapsed, 2.0)

    quoted_is = 'msg "\u00e9 this' + (" " * 20_000) + 'x" end'
    output, elapsed = _timed_scrub_median_sec(
        te_mod.scrub_sensitive_text, quoted_is, trials=2
    )
    self.assertEqual(output, quoted_is)
    self.assertLess(elapsed, 2.0)
    self.assertTrue(te_mod._might_contain_kv('"password"\u00a0is\nx'))
    self.assertFalse(te_mod._might_contain_kv("\u00e9 this" + " " * 50))

  def test_fallback_keeps_combining_marks_like_main(self) -> None:
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    for text in ("cafe\u0301 here", "love \u2764\ufe0f"):
      with self.subTest(text=text):
        self.assertEqual(
            te_mod._scrub_unescaped_fallback(
                text, depth=3, fail_closed_escapes=False
            ),
            text,
        )
    self.assertTrue(
        te_mod._has_disallowed_fallback_escapes(r"pass\udb40\udd00word")
    )
    self.assertFalse(
        te_mod._has_disallowed_fallback_escapes(r"x \ud83d\ude00 y")
    )

  def test_shared_fallback_unicode_guards_and_fast_space_norm_parity(
      self,
  ) -> None:
    import analytics.table_guard as tg_mod  # noqa: PLC0415
    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    # Shared table_guard supplementary code-point guard (L/N/P/S only).
    for safe_cp in (0x1F600, 0x1D400, 0x1D7CE, 0x10100):
      self.assertTrue(
          tg_mod.is_safe_fallback_supplementary_codepoint(safe_cp),
          hex(safe_cp),
      )
    for unsafe_cp in (
        0xE0001,
        0xE0100,
        0xE01EF,
        0xF0000,
        0x2FFFF,
        0x11001,
        0xD800,
        0x0041,
        0x110000,
        -1,
        True,
    ):
      self.assertFalse(
          tg_mod.is_safe_fallback_supplementary_codepoint(unsafe_cp),
          repr(unsafe_cp),
      )

    # Shared table_guard literal non-ASCII fail-closed guard.
    for allowed_text in (
        "plain ascii",
        "cafe\u0301 here",
        "love \u2764\ufe0f",
        "line\u2028sep\u2029ok",
        "emoji \U0001f600 ok",
    ):
      self.assertFalse(
          tg_mod.has_disallowed_fallback_non_ascii_char(allowed_text),
          repr(allowed_text),
      )
    for blocked_text in (
        "a\u00a0b",
        "a\u200bb",
        "a\x85b",
        "a\U000e0001b",
        "a\U000e0100b",
        "a\U000e01efb",
        "a\U000f0000b",
        "a\U0002ffffb",
        "a\ud800b",
    ):
      self.assertTrue(
          tg_mod.has_disallowed_fallback_non_ascii_char(blocked_text),
          repr(blocked_text),
      )

    # Single-backslash ASCII fast path matches general Unicode space normalizer.
    for raw_in, exp_out, exp_smug in (
        (r"a\u00a0b\u2028c\u2029d", "a b\u2028c\u2029d", False),
        (r"a\u00A0b\u3000c\u200A", "a b c ", False),
        (r"a\U00a0b", "a b", False),
        (r"a\\u00a0b", r"a\\u00a0b", False),
        (r"a\\\u00a0b", "a\\\\ b", False),
        (r"a\u0026b\u200bc", r"a\u0026b\u200bc", False),
        ("a\\\u00a0b", "a\\ b", True),
        ("a\\\u2028b", "a\\\u2028b", True),
    ):
      with self.subTest(raw_in=repr(raw_in)):
        self.assertEqual(
            te_mod._normalize_single_layer_unicode_spaces_with_meta(raw_in),
            (exp_out, exp_smug),
        )
    self.assertEqual(
        te_mod._normalize_single_layer_unicode_spaces_with_meta(
            r"a\u00a0b\u2028", preserve_hws=True
        ),
        ("a\u00a0b\u2028", False),
    )

    # Fallback PEM header normalization still fails closed on nested escapes
    # while scrubbing Unicode-spaced PEM blocks cleanly.
    pem_unicode = (
        r"-----BEGIN\u00a0PRIVATE\u3000KEY-----\n"
        r"MIIEvQSecretTail99\n-----END\u00a0PRIVATE KEY-----\nINFO: ok"
    )
    self.assertEqual(
        te_mod._scrub_unescaped_fallback(
            pem_unicode, depth=3, fail_closed_escapes=False
        ),
        r"[REDACTED]\nINFO: ok",
    )
    pem_nested = (
        r"-----BEGIN\\u00a0PRIVATE KEY-----\\n"
        r"MIIEvQSecretTail99\\n-----END PRIVATE KEY-----"
    )
    self.assertEqual(
        te_mod._scrub_unescaped_fallback(
            pem_nested, depth=3, fail_closed_escapes=False
        ),
        "[REDACTED]",
    )

  def test_pem_fragments_large_dup_keys_unicode_spaces_bare_jwt_and_bool_parity(
      self,
  ) -> None:
    import base64  # noqa: PLC0415

    import analytics.trajectory_extractor as te_mod  # noqa: PLC0415

    scrub_sensitive_data = te_mod.scrub_sensitive_data
    scrub_sensitive_text = te_mod.scrub_sensitive_text

    # 1. Truncated PEM short 8/12-char Base64 body & partial END fragments.
    self.assertEqual(
        scrub_sensitive_data(
            ["-----BEGIN PRIVATE KEY-----", "QUJDREVG", "ERROR: CARD_EXPIRED"]
        ),
        ["[REDACTED]", "ERROR: CARD_EXPIRED"],
    )
    self.assertEqual(
        scrub_sensitive_data(
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVGR0hJ",
                "ERROR: CARD_EXPIRED",
            ]
        ),
        ["[REDACTED]", "ERROR: CARD_EXPIRED"],
    )
    self.assertEqual(
        json.loads(
            scrub_sensitive_text(
                json.dumps(
                    [
                        "-----BEGIN PRIVATE KEY-----",
                        "QUJDREVG",
                        "ERROR: CARD_EXPIRED",
                    ]
                )
            )
        ),
        ["[REDACTED]", "ERROR: CARD_EXPIRED"],
    )
    self.assertEqual(
        scrub_sensitive_text(
            "-----BEGIN PRIVATE KEY-----\nQUJDREVG\nERROR: CARD_EXPIRED"
        ),
        "[REDACTED]\nERROR: CARD_EXPIRED",
    )
    self.assertEqual(
        scrub_sensitive_data(
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVG",
                "HTTP503",
                "RETRY",
                "ECONNRESET",
                "ECONNREFUSED",
                "CONTINUE",
                "INFO",
            ]
        ),
        [
            "[REDACTED]",
            "HTTP503",
            "RETRY",
            "ECONNRESET",
            "ECONNREFUSED",
            "CONTINUE",
            "INFO",
        ],
    )
    for frag in (
        "-----END",
        "-----END RSA",
        "-----END RSA PRIVATE",
        "-----END RSA PRIVATE KEY----",
    ):
      with self.subTest(truncated_pem_end=frag):
        self.assertEqual(
            scrub_sensitive_data(
                ["-----BEGIN PRIVATE KEY-----", "QUJDREVG", frag, "INFO: done"]
            ),
            ["[REDACTED]", "INFO: done"],
        )
        self.assertEqual(
            json.loads(
                scrub_sensitive_text(
                    json.dumps(
                        [
                            "-----BEGIN PRIVATE KEY-----",
                            "QUJDREVG",
                            frag,
                            "INFO: done",
                        ]
                    )
                )
            ),
            ["[REDACTED]", "INFO: done"],
        )
        self.assertEqual(
            scrub_sensitive_data(
                [
                    "-----BEGIN PRIVATE KEY-----\nQUJDREVG\n"
                    + frag
                    + "\nINFO: done"
                ]
            ),
            ["[REDACTED]\nINFO: done"],
        )
        self.assertEqual(
            scrub_sensitive_data(
                [
                    "-----BEGIN PRIVATE KEY-----",
                    "QUJDREVG",
                    frag + "\nINFO: done",
                ]
            ),
            ["[REDACTED]\nINFO: done"],
        )
        self.assertEqual(
            scrub_sensitive_text(
                f"-----BEGIN PRIVATE KEY-----\nQUJDREVG\n{frag}\nINFO: done"
            ),
            "[REDACTED]\nINFO: done",
        )
    for kept_end in (
        "-----END LOG-----",
        "-----END CERTIFICATE-----",
        "-----END CERTIFICATE---",
        "-----END LOG--",
        "-----END RSA PUBLIC--",
        "-----END RSA PUBLIC",
        "-----END MESSAGE",
        "-----END CERT",
        "-----END CSR",
        "-----END PKCS7",
        "-----END TRACE",
        "-----END SECTION",
    ):
      with self.subTest(preserved_pem_end=kept_end):
        elems = [
            "-----BEGIN PRIVATE KEY-----",
            "QUJDREVG",
            kept_end,
            "INFO: done",
        ]
        self.assertEqual(
            scrub_sensitive_data(elems),
            ["[REDACTED]", kept_end, "INFO: done"],
        )
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(elems))),
            ["[REDACTED]", kept_end, "INFO: done"],
        )
        self.assertEqual(
            scrub_sensitive_text(
                f"-----BEGIN PRIVATE KEY-----\nQUJDREVG\n{kept_end}\nINFO: done"
            ),
            f"[REDACTED]\n{kept_end}\nINFO: done",
        )
    pem_1k = (
        "-----BEGIN PRIVATE KEY-----\n"
        + ("QUJDREVG\n" * 1000)
        + "-----END RSA\nINFO: done"
    )
    pem_4k = (
        "-----BEGIN PRIVATE KEY-----\n"
        + ("QUJDREVG\n" * 4000)
        + "-----END RSA\nINFO: done"
    )
    out_pem_1k, dt_pem_1k = _timed_scrub_median_sec(
        scrub_sensitive_text, pem_1k
    )
    out_pem_4k, dt_pem_4k = _timed_scrub_median_sec(
        scrub_sensitive_text, pem_4k
    )
    self.assertEqual(out_pem_1k, "[REDACTED]\nINFO: done")
    self.assertEqual(out_pem_4k, "[REDACTED]\nINFO: done")
    self.assertLess(dt_pem_4k, 2.0)
    self.assertLess(dt_pem_4k / max(dt_pem_1k, 0.005), 6.0)

    # 2. >16 KiB duplicate-key normalization, >128 KiB PEM fallback, O(N) scan.
    pad_entries = [f'"k_{i:04d}": {i}' for i in range(1800)]
    obj_24k = (
        "{"
        + ", ".join(pad_entries)
        + ', "a": 1, "a": 2, "password": "s3cr3t", "token": "s1",'
        + ' "token": "safe"}'
    )
    self.assertGreater(len(obj_24k), 24_000)
    self.assertLess(len(obj_24k), 131_072)
    for prefix_label, raw_obj in (
        ("standalone", obj_24k),
        ("prefixed", "log: " + obj_24k),
    ):
      with self.subTest(dup_key_24k=prefix_label):
        scrubbed_24k = scrub_sensitive_text(raw_obj)
        json_part = (
            scrubbed_24k[5:] if prefix_label == "prefixed" else scrubbed_24k
        )
        parsed_24k = json.loads(json_part)
        self.assertEqual(parsed_24k["a"], 1)
        self.assertEqual(parsed_24k["a#2"], 2)
        self.assertEqual(parsed_24k["password"], "[REDACTED]")
        self.assertEqual(parsed_24k["token"], "[REDACTED]")
        self.assertEqual(parsed_24k["token#2"], "[REDACTED]")
        self.assertEqual(parsed_24k["k_0000"], 0)
        self.assertEqual(parsed_24k["k_1799"], 1799)

    big_pad_rows = [f"log_row_{i:04d}_" + ("x" * 60) for i in range(1800)]
    arr_140k = json.dumps(
        [
            *big_pad_rows,
            "-----BEGIN PRIVATE KEY-----",
            "QUJDREVG",
            "-----END RSA",
            "ERROR: CARD_EXPIRED",
        ]
    )
    self.assertGreater(len(arr_140k), 131_072)
    out_arr_140k = scrub_sensitive_text(arr_140k)
    self.assertNotIn("QUJDREVG", out_arr_140k)
    parsed_140k = json.loads(out_arr_140k)
    self.assertEqual(parsed_140k[-1], "ERROR: CARD_EXPIRED")
    self.assertEqual(parsed_140k[-2], "[REDACTED]")

    for mal_label, p_250k, p_1m in (
        ("open_braces", "{" * 250_000, "{" * 1_000_000),
        (
            "unclosed_kv",
            '{"x": ' * 10 + (" " * 250_000),
            '{"x": ' * 10 + (" " * 1_000_000),
        ),
        (
            "open_then_empty",
            "{" + ("{}" * 125_000),
            "{" + ("{}" * 500_000),
        ),
    ):
      with self.subTest(malformed_json_scaling=mal_label):
        _, dt_small = _timed_scrub_median_sec(scrub_sensitive_text, p_250k)
        _, dt_large = _timed_scrub_median_sec(scrub_sensitive_text, p_1m)
        self.assertLess(dt_large, 2.0)
        self.assertLess(dt_large / max(dt_small, 0.005), 6.0)

    # Pin _MAX_EMBEDDED_JSON_FAIL_BUDGET (262,144) below vs above threshold.
    dup_obj = '{"a": 1, "a": 2, "secret": "S3CR3T_262K"}'
    mal_40k = '{"bad": ' + ("x" * 40_000) + "} "
    out_40k = scrub_sensitive_text(mal_40k + dup_obj)
    self.assertNotIn("S3CR3T_262K", out_40k)
    parsed_40k_tail = json.loads(out_40k[len(mal_40k) :])
    self.assertEqual(parsed_40k_tail["a"], 1)
    self.assertEqual(parsed_40k_tail["a#2"], 2)
    self.assertEqual(parsed_40k_tail["secret"], "[REDACTED]")

    mal_270k = ('{"bad": ' + ("x" * 100_000) + "} ") * 3
    out_270k = scrub_sensitive_text(mal_270k + dup_obj)
    self.assertNotIn("S3CR3T_262K", out_270k)
    self.assertNotIn("a#2", out_270k)
    self.assertIn('"a": 1, "a": 2', out_270k)

    # 3. Oversized (>512 KiB) single-layer fallback non-ASCII Zs/Zl/Zp spaces.
    pad_540k = "x" * 540_000
    for nl_prefix in ("", "\n"):
      msg_unicode = (
          pad_540k
          + nl_prefix
          + "STATUS:\u00a0CARD_EXPIRED\u2028Bearer\u00a0S3CR3T"
          + "\u3000password=P4SS\u2029final ok"
      )
      for ensure_ascii in (False, True):
        with self.subTest(
            oversized_unicode_ws=ensure_ascii, has_nl=bool(nl_prefix)
        ):
          payload_u = json.dumps(
              {"log": msg_unicode, "status": "CARD_EXPIRED"},
              ensure_ascii=ensure_ascii,
          )
          out_u = scrub_sensitive_text(payload_u)
          parsed_u = json.loads(out_u)
          self.assertEqual(parsed_u["status"], "CARD_EXPIRED")
          self.assertIn("CARD_EXPIRED", parsed_u["log"])
          self.assertIn("final ok", parsed_u["log"])
          self.assertNotIn("S3CR3T", out_u)
          self.assertNotIn("P4SS", out_u)

    for bad_label, bad_esc in (
        ("double_bs_nbsp", r"\\u00a0"),
        ("cf_zwsp", r"\u200b"),
        ("cf_rlo", r"\u202e"),
        ("cc_esc", r"\u001b"),
        ("cc_nel", r"\u0085"),
        ("cc_tab_u", r"\u0009"),
    ):
      with self.subTest(fail_closed_unicode_escape=bad_label):
        raw_bad = (
            '{"log": "'
            + pad_540k
            + bad_esc
            + 'Bearer S3CR3T", "status": "CARD_EXPIRED"}'
        )
        out_bad = scrub_sensitive_text(raw_bad)
        parsed_bad = json.loads(out_bad)
        self.assertEqual(parsed_bad["log"], "[REDACTED]")
        self.assertEqual(parsed_bad["status"], "CARD_EXPIRED")

    for lit_bad in ("\u200b", "\u202e", "\x1b", "\x85"):
      with self.subTest(fail_closed_literal_char=repr(lit_bad)):
        raw_lit = json.dumps(
            {"log": pad_540k + "\n" + lit_bad + "Bearer S3CR3T"},
            ensure_ascii=False,
        )
        self.assertEqual(
            json.loads(scrub_sensitive_text(raw_lit))["log"], "[REDACTED]"
        )

    u_unit = "a\u00a0b\u2028"
    u_550k = json.dumps(
        {"log": (u_unit * 39_285) + "Bearer\u00a0S3CR3T\u2029CARD_EXPIRED"},
        ensure_ascii=True,
    )
    u_2_2m = json.dumps(
        {
            "log": (u_unit * (39_285 * 4))
            + "Bearer\u00a0S3CR3T\u2029CARD_EXPIRED"
        },
        ensure_ascii=True,
    )
    out_u550k, dt_u550k = _timed_scrub_median_sec(scrub_sensitive_text, u_550k)
    out_u2_2m, dt_u2_2m = _timed_scrub_median_sec(scrub_sensitive_text, u_2_2m)
    self.assertNotIn("S3CR3T", out_u550k)
    self.assertNotIn("S3CR3T", out_u2_2m)
    self.assertIn("CARD_EXPIRED", out_u2_2m)
    self.assertLess(dt_u2_2m, 2.5)
    self.assertLess(dt_u2_2m / max(dt_u550k, 0.005), 6.0)

    # 4. Bare JWTs (eyJ...) without key/Bearer + JOSE guard + O(N) scaling.
    def _b64u(raw_s: str) -> str:
      return (
          base64.urlsafe_b64encode(raw_s.encode("utf-8"))
          .decode("ascii")
          .rstrip("=")
      )

    jws_hs = f'{_b64u(json.dumps({"alg": "HS256"}))}.{_b64u(json.dumps({"sub": "u1"}))}.sigval12'
    jws_rs = f'{_b64u(json.dumps({"alg": "RS256"}))}.{_b64u(json.dumps({"sub": "u2"}))}.rsasig99'
    jws_none = f'{_b64u(json.dumps({"alg": "none"}))}.{_b64u(json.dumps({"sub": "u3"}))}.'
    jwe_tok = f'{_b64u(json.dumps({"alg": "RSA-OAEP", "enc": "A256GCM"}))}.ekey.iviv.ctct.tagg'

    self.assertEqual(
        scrub_sensitive_text(f"see {jws_hs} ok"), "see [REDACTED] ok"
    )
    self.assertEqual(scrub_sensitive_text(f"see {jws_rs}."), "see [REDACTED].")
    self.assertEqual(
        scrub_sensitive_text(f"file /path/{jws_hs}.json"),
        "file /path/[REDACTED].json",
    )
    self.assertEqual(
        scrub_sensitive_text(f"n {jws_none} ok"), "n [REDACTED] ok"
    )
    self.assertEqual(scrub_sensitive_text(f"e {jwe_tok} ok"), "e [REDACTED] ok")
    for non_jwt in (
        "eyJnot_json_header.some_payload_val.some_sig_val",
        "eyJmb28iOjF9.eyJiYXIiOjJ9.c2ln",
        "v1.2.3-rc1.0 com.google.cloud.v1",
    ):
      self.assertEqual(scrub_sensitive_text(non_jwt), non_jwt)
    self.assertEqual(
        scrub_sensitive_text("auth: eyJhbGciOiJIUzI1NiJ9= CARD_EXPIRED"),
        "auth: [REDACTED] CARD_EXPIRED",
    )
    self.assertEqual(
        scrub_sensitive_data({jws_hs: "val"}), {"[REDACTED]": "val"}
    )

    esc_small = json.dumps({"note": f"line1\n{jws_hs}\tCARD_EXPIRED"})
    self.assertNotIn(jws_hs, scrub_sensitive_text(esc_small))
    self.assertIn("CARD_EXPIRED", scrub_sensitive_text(esc_small))

    esc_big = (
        '{"log": "' + pad_540k + r"\n" + jws_hs + '", "status": "CARD_EXPIRED"}'
    )
    parsed_esc_big = json.loads(scrub_sensitive_text(esc_big))
    self.assertNotIn(jws_hs, parsed_esc_big["log"])
    self.assertIn("[REDACTED]", parsed_esc_big["log"])
    self.assertEqual(parsed_esc_big["status"], "CARD_EXPIRED")

    self.assertEqual(
        scrub_sensitive_text(repr(f"a\n{jws_hs}")),
        repr("a\n[REDACTED]"),
    )
    self.assertEqual(scrub_sensitive_text(f"a\\n{jws_hs}"), "a\\n[REDACTED]")
    safe_non_jwt = f"a\\\\n{_b64u('not_json')}.payload.sig"
    self.assertEqual(scrub_sensitive_text(safe_non_jwt), safe_non_jwt)

    hdr_pad2 = base64.urlsafe_b64encode(b'{"alg":"HS256","kid":"1"}').decode(
        "ascii"
    )
    self.assertTrue(hdr_pad2.endswith("=="))
    jws_pad = f'{hdr_pad2}.{_b64u(json.dumps({"sub": "u4"}))}.SigValAbcd'
    hdr_dir = _b64u(json.dumps({"alg": "dir", "enc": "A256GCM"}))
    iv_12 = base64.urlsafe_b64encode(b"\x01" * 12).decode("ascii").rstrip("=")
    ct_8 = base64.urlsafe_b64encode(b"\x02" * 8).decode("ascii").rstrip("=")
    tag_16 = base64.urlsafe_b64encode(b"\x03" * 16).decode("ascii").rstrip("=")
    jwe_dir = f"{hdr_dir}..{iv_12}.{ct_8}.{tag_16}"
    hdr_hs = _b64u(json.dumps({"alg": "HS256"}))
    jws_17k = f"{hdr_hs}." + ("A" * 17_000) + ".SigValAbcd"
    jws_30k = f"{hdr_hs}." + ("A" * 30_000) + ".SigValAbcd"
    for bare_inp, bare_exp in (
        (f"auth.{jws_hs} ok", "auth.[REDACTED] ok"),
        (f"Done.{jws_hs} ok", "Done.[REDACTED] ok"),
        (f"jwt.{jws_hs} ok", "jwt.[REDACTED] ok"),
        (f"eyJbad.{jws_hs} ok", "eyJbad.[REDACTED] ok"),
        (f"file {jws_hs}.json.gz ok", "file [REDACTED].json.gz ok"),
        (f"t {jws_hs}.1.2 ok", "t [REDACTED].1.2 ok"),
        (
            "com.google.cloud.bigquery.v2.eyJfoo.bar.baz",
            "com.google.cloud.bigquery.v2.eyJfoo.bar.baz",
        ),
        (f"p {jws_pad} ok", "p [REDACTED] ok"),
        (f"e {jwe_dir} ok", "e [REDACTED] ok"),
        (f"big17 {jws_17k} ok", "big17 [REDACTED] ok"),
        (f"big30 {jws_30k} ok", "big30 [REDACTED] ok"),
    ):
      with self.subTest(bare_jwt_boundary=bare_inp[:32]):
        self.assertEqual(scrub_sensitive_text(bare_inp), bare_exp)

    for jwt_pat, count_50k, count_200k in (
        ("eyJAA.", 8300, 33200),
        ("eyJ", 16600, 66600),
        ("eyJbad.", 7100, 28400),
    ):
      p_j50 = jws_hs + " " + (jwt_pat * count_50k)
      p_j200 = jws_hs + " " + (jwt_pat * count_200k)
      out_j50, dt_j50 = _timed_scrub_median_sec(scrub_sensitive_text, p_j50)
      out_j200, dt_j200 = _timed_scrub_median_sec(scrub_sensitive_text, p_j200)
      self.assertTrue(out_j50.startswith("[REDACTED] "))
      self.assertTrue(out_j200.startswith("[REDACTED] "))
      self.assertLess(dt_j200, 2.0)
      self.assertLess(dt_j200 / max(dt_j50, 0.005), 6.0)

    # 6d. Cross-size None/bool parity between data and text scrubbers.
    for pad_len in (0, 25_000, 200_000, 550_000):
      with self.subTest(none_bool_parity_pad=pad_len):
        obj_nb = {
            "pad": "x" * pad_len,
            "password": None,
            "api_key": True,
            "secret": False,
            "password.token_count": False,
            "token_count": None,
            "step1.token_count": False,
            "auth.token_count": False,
            "input_token_count": False,
        }
        res_data = scrub_sensitive_data(obj_nb)
        res_text = json.loads(scrub_sensitive_text(json.dumps(obj_nb)))
        self.assertEqual(res_data, res_text)
        self.assertEqual(res_data["password"], "[REDACTED]")
        self.assertEqual(res_data["api_key"], "[REDACTED]")
        self.assertEqual(res_data["secret"], "[REDACTED]")
        self.assertEqual(res_data["password.token_count"], "[REDACTED]")
        self.assertIsNone(res_data["token_count"])
        self.assertIs(res_data["step1.token_count"], False)
        self.assertIs(res_data["auth.token_count"], False)
        self.assertIs(res_data["input_token_count"], False)
    self.assertEqual(
        scrub_sensitive_text("auth:v1:token_count: false"),
        "auth:v1:token_count: false",
    )

    # 7. Unicode backslash ReDoS scaling, Zs/Zl/Zp separation & short PEM tails.
    for suffix in ("X", "u1234", "u00a0"):
      with self.subTest(unicode_norm_redos_suffix=suffix):
        s_20k = ("\\" * 20_000) + suffix
        s_80k = ("\\" * 80_000) + suffix
        s_530k = ("\\" * 530_000) + suffix
        out_20k, dt_20k = _timed_scrub_median_sec(
            te_mod._normalize_single_layer_unicode_spaces, s_20k, trials=1
        )
        out_80k, dt_80k = _timed_scrub_median_sec(
            te_mod._normalize_single_layer_unicode_spaces, s_80k, trials=1
        )
        out_530k, dt_530k = _timed_scrub_median_sec(
            te_mod._normalize_single_layer_unicode_spaces, s_530k, trials=1
        )
        self.assertEqual(out_20k, s_20k)
        self.assertEqual(out_80k, s_80k)
        self.assertEqual(out_530k, s_530k)
        self.assertLess(dt_80k, 2.0)
        self.assertLess(dt_80k / max(dt_20k, 0.005), 6.0)
        self.assertLess(dt_530k, 2.0)

    pem_540k_u2028 = json.dumps(
        {
            "pem": (
                "-----BEGIN PRIVATE KEY-----\u2028"
                "MIIEvgIBADANBgkq\u2028ERROR: CARD_EXPIRED"
            ),
            "pad": pad_540k,
        },
        ensure_ascii=False,
    )
    parsed_pem_540k = json.loads(scrub_sensitive_text(pem_540k_u2028))
    self.assertEqual(
        parsed_pem_540k["pem"], "[REDACTED]\u2028ERROR: CARD_EXPIRED"
    )

    for ea in (False, True):
      with self.subTest(long_pem_u2028_ensure_ascii=ea):
        long_pem_540k_u2028 = json.dumps(
            {
                "log": (
                    pad_540k
                    + "\u2028-----BEGIN PRIVATE KEY-----\u2028"
                    + "MIIEvgIBADANBgkq\u2028ERROR: CARD_EXPIRED"
                ),
            },
            ensure_ascii=ea,
        )
        raw_long_pem = scrub_sensitive_text(long_pem_540k_u2028)
        if ea:
          self.assertNotIn("\u2028", raw_long_pem)
        parsed_long_pem = json.loads(raw_long_pem)["log"]
        self.assertNotIn("MIIEvgIBADANBgkq", parsed_long_pem)
        self.assertTrue(
            parsed_long_pem.endswith("[REDACTED]\u2028ERROR: CARD_EXPIRED")
        )

    pw_540k_double_ls = json.dumps(
        {
            "note": "prefix password\u2028\u2028=\u2028\u2028SecretVal",
            "pad": pad_540k,
        },
        ensure_ascii=False,
    )
    out_pw_540k = scrub_sensitive_text(pw_540k_double_ls)
    self.assertNotIn("SecretVal", out_pw_540k)
    self.assertIn("prefix password", out_pw_540k)

    for ea_q in (False, True):
      with self.subTest(quoted_double_ls_ensure_ascii=ea_q):
        ls_sep = "\\u2028" if ea_q else "\u2028"
        q_540k_double_ls = (
            '{"note": "\\"password\\"'
            + ls_sep
            + ":"
            + ls_sep
            + ls_sep
            + 'SecretVal", "pad": "'
            + pad_540k
            + '", "status": "CARD_EXPIRED"}'
        )
        parsed_q_540k = json.loads(scrub_sensitive_text(q_540k_double_ls))
        self.assertNotIn("SecretVal", parsed_q_540k["note"])
        self.assertIn("[REDACTED]", parsed_q_540k["note"])
        self.assertEqual(parsed_q_540k["status"], "CARD_EXPIRED")

    for smuggle_ch in ("\u00a0", "\u2028"):
      with self.subTest(odd_bs_unicode_smuggle=repr(smuggle_ch)):
        smuggle_raw = (
            '{"log": "'
            + pad_540k
            + "\\"
            + smuggle_ch
            + 'Bearer S3CR3T", "status": "CARD_EXPIRED"}'
        )
        parsed_smug = json.loads(scrub_sensitive_text(smuggle_raw))
        self.assertEqual(parsed_smug["log"], "[REDACTED]")
        self.assertEqual(parsed_smug["status"], "CARD_EXPIRED")

    for u_in, u_exp in (
        ("password\u00a0=\u00a0Secret123", "password\u00a0=\u00a0[REDACTED]"),
        ("password\u2028=\u2028Secret123", "password\u2028=\u2028[REDACTED]"),
        ("password=P4SS\u00a0WORD", "password=[REDACTED]\u00a0WORD"),
        (
            '{"msg": "password\\u2028=\\u2028Secret123"}',
            '{"msg":"password\u2028=\u2028[REDACTED]"}',
        ),
        ("Cookie: sid=First;\u00a0other=Second", "Cookie: [REDACTED]"),
        ("Cookie: sid\u2028=\u2028First", "Cookie: [REDACTED]"),
        ("Cookie: sid=\u2028First", "Cookie: [REDACTED]"),
        ("Cookie: sid=\u2028ERROR: ok", "Cookie: [REDACTED]\u2028ERROR: ok"),
        ("Cookie: sid=\u2028info: ok", "Cookie: [REDACTED]\u2028info: ok"),
        (
            "Cookie: sid= \u2028ERROR: CARD_EXPIRED",
            "Cookie: [REDACTED] \u2028ERROR: CARD_EXPIRED",
        ),
        (
            "-----BEGIN PRIVATE KEY-----\u2028QUJDREVGa2V5\u2028ERROR: ok",
            "[REDACTED]\u2028ERROR: ok",
        ),
    ):
      with self.subTest(unicode_small_parity=repr(u_in[:40])):
        self.assertEqual(scrub_sensitive_text(u_in), u_exp)
    self.assertEqual(
        scrub_sensitive_data(
            ["-----BEGIN PRIVATE KEY-----\u2028QUJDREVGa2V5\u2028ERROR: ok"]
        ),
        ["[REDACTED]\u2028ERROR: ok"],
    )

    for p1_name, p1_tail, p1_exp_suffix in (
        (
            "cookie_ls_err_nl",
            "\nCookie: sid=\u2028ERROR: CARD_EXPIRED",
            "Cookie: [REDACTED]\u2028ERROR: CARD_EXPIRED",
        ),
        (
            "cookie_ls_err_ls",
            "\u2028Cookie: sid=\u2028ERROR: CARD_EXPIRED",
            "Cookie: [REDACTED]\u2028ERROR: CARD_EXPIRED",
        ),
        (
            "cookie_ls_info",
            "\nCookie: sid=\u2028info: ok",
            "Cookie: [REDACTED]\u2028info: ok",
        ),
        (
            "cookie_ls_space_err",
            "\nCookie: sid= \u2028ERROR: CARD_EXPIRED",
            "Cookie: [REDACTED] \u2028ERROR: CARD_EXPIRED",
        ),
        (
            "distant_ls_cookie_nl_err",
            "\u2028diag_event\nCookie: sid=\nERROR: CARD_EXPIRED",
            "Cookie: [REDACTED]\nERROR: CARD_EXPIRED",
        ),
        (
            "distant_ls_token_nl2_err",
            "\u2028diag_event\ntoken:\n\nERROR: CARD_EXPIRED",
            "token:\n\nERROR: CARD_EXPIRED",
        ),
        (
            "distant_ls_check_pw_nl_colon",
            "\u2028diag_event\ncheck password\n: CARD_EXPIRED",
            "check password\n: CARD_EXPIRED",
        ),
        (
            "cookie_ls_info_done",
            "\nCookie: sid=First\u2028INFO: done",
            "Cookie: [REDACTED]\u2028INFO: done",
        ),
        (
            "pw_ls_eq",
            "\u2028password\u2028=\u2028MySecretA",
            "password\u2028=\u2028[REDACTED]",
        ),
    ):
      small_val = json.loads(
          scrub_sensitive_text(json.dumps({"log": "ok " + p1_tail}))
      )["log"]
      self.assertTrue(small_val.endswith(p1_exp_suffix))
      for ea in (False, True):
        with self.subTest(fallback_ls_parity=p1_name, ensure_ascii=ea):
          big_raw = scrub_sensitive_text(
              json.dumps({"log": pad_540k + p1_tail}, ensure_ascii=ea)
          )
          if ea:
            self.assertNotIn("\u2028", big_raw)
            self.assertNotIn("\u2029", big_raw)
          big_val = json.loads(big_raw)["log"]
          self.assertTrue(big_val.endswith(p1_exp_suffix))

    for pem_frag in (
        "QUJD",
        "QUJDREV",
        "MIIEOWIBAA",
        "MIIEOWIBAAKCAQ",
        "MIIBVQIBADANBGK",
    ):
      with self.subTest(short_pem_frag=pem_frag):
        self.assertEqual(
            scrub_sensitive_text(
                f"-----BEGIN RSA PRIVATE KEY-----\n{pem_frag}\nINFO: ok"
            ),
            "[REDACTED]\nINFO: ok",
        )
        self.assertEqual(
            scrub_sensitive_data(
                ["-----BEGIN RSA PRIVATE KEY-----", pem_frag, "INFO: ok"]
            ),
            ["[REDACTED]", "INFO: ok"],
        )
    self.assertEqual(
        scrub_sensitive_data(
            [
                "-----BEGIN RSA PRIVATE KEY-----",
                "QUJD",
                "-----END RSA",
                "INFO: ok",
            ]
        ),
        ["[REDACTED]", "INFO: ok"],
    )

    pem_pad_rows = ["safe log row " + ("x" * 200) for _ in range(700)]
    for pem_arr_name, pem_elems, pem_exp in (
        (
            "cont_plus_second_begin",
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVG",
                (
                    "MIIEowIBAAKCAQEASecret2\n"
                    "-----BEGIN PRIVATE KEY-----\n"
                    "MIIEowIBAAKCAQEASecret3\nINFO: ok"
                ),
            ],
            ["[REDACTED]\n[REDACTED]\nINFO: ok"],
        ),
        (
            "partial_end_plus_second_begin",
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVG",
                (
                    "-----END RSA\n"
                    "-----BEGIN PRIVATE KEY-----\n"
                    "MIIEowIBAAKCAQEASecret3\nINFO: ok"
                ),
            ],
            ["[REDACTED]\n[REDACTED]\nINFO: ok"],
        ),
        (
            "unclosed_second_begin_spans_next_elem",
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJD",
                "MIIEowIBAAKCAQEASecret2\n-----BEGIN PRIVATE KEY-----",
                "MIIEowIBAAKCAQEASecret3",
                "INFO: ok",
            ],
            ["[REDACTED]\n[REDACTED]", "INFO: ok"],
        ),
        (
            "diag_before_second_begin",
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVG",
                "INFO: ok\n-----BEGIN PRIVATE KEY-----\nMIIEowIBAAKCAQEASecret3",
            ],
            ["[REDACTED]", "INFO: ok\n[REDACTED]"],
        ),
        (
            "first_line_second_begin",
            [
                "-----BEGIN PRIVATE KEY-----",
                "QUJDREVG",
                "-----BEGIN PRIVATE KEY-----\nMIIEowIBAAKCAQEASecret3\nINFO: ok",
            ],
            ["[REDACTED]", "[REDACTED]\nINFO: ok"],
        ),
    ):
      with self.subTest(multiline_pem_array=pem_arr_name):
        self.assertEqual(scrub_sensitive_data(pem_elems), pem_exp)
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(pem_elems))), pem_exp
        )
        big_pem_arr = json.dumps(pem_pad_rows + pem_elems)
        self.assertGreater(len(big_pem_arr), 131_072)
        parsed_big_arr = json.loads(scrub_sensitive_text(big_pem_arr))
        self.assertEqual(parsed_big_arr[len(pem_pad_rows) :], pem_exp)

    # Verify documented bare-JWT bounds (512 hdr, 65536 payload) & keyed fallback.
    hdr_499 = _b64u(json.dumps({"alg": "HS256", "k": "a" * 350}))
    self.assertLessEqual(len(hdr_499), 512)
    jws_hdr_ok = f"{hdr_499}.{_b64u(json.dumps({'sub': 'u'}))}.SigValAbcd"
    self.assertEqual(
        scrub_sensitive_text(f"t {jws_hdr_ok} ok"), "t [REDACTED] ok"
    )
    hdr_over = _b64u(json.dumps({"alg": "HS256", "k": "a" * 400}))
    self.assertGreater(len(hdr_over), 512)
    jws_hdr_over = f"{hdr_over}.{_b64u(json.dumps({'sub': 'u'}))}.SigValAbcd"
    jws_pay_over = f"{hdr_hs}." + ("A" * 66_000) + ".SigValAbcd"
    for over_tok in (jws_hdr_over, jws_pay_over):
      self.assertEqual(
          scrub_sensitive_text(f"t {over_tok} ok"), f"t {over_tok} ok"
      )
      self.assertEqual(
          scrub_sensitive_text(f"Bearer {over_tok} ok"), "Bearer [REDACTED] ok"
      )
      self.assertEqual(
          scrub_sensitive_data({"token": over_tok}), {"token": "[REDACTED]"}
      )

    for safe_diag_tok in (
        "HTTP503",
        "HTTP401",
        "RETRY",
        "ABORT",
        "ECONNRESET",
        "ECONNREFUSED",
        "ERROR",
        "TIMEOUT",
        "CARD_EXPIRED",
        "INFO",
        "WARN",
        "FAIL",
        "PASS",
        "DONE",
        "NOTREADY",
        "TIMEOUTS",
        "DATALOSS",
        "UNAUTHENTICATED",
        "WARNING",
        "EXCEPTION",
        "SIGKILL",
        "SIGTERM",
        "SIGINT",
        "SIGSEGV",
        "SIGABRT",
        "SIGUSR1",
        "CRASHED",
        "UNKNOWN",
        "PENDING",
        "RUNNING",
        "SKIPPED",
        "BLOCKED",
        "SUCCESS",
        "HEALTHY",
        "UNHEALTHY",
        "PANIC",
        "FATAL",
        "DEBUG",
        "TRACE",
        "NOTICE",
        "ALERT",
        "EMERG",
        "EREMOTEIO",
        "ENOTRECOVERABLE",
        "ECANCELLED",
    ):
      with self.subTest(safe_pem_adjacent_token=safe_diag_tok):
        diag_elems = [
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEowIBAAKCAQEA",
            safe_diag_tok,
        ]
        self.assertEqual(
            scrub_sensitive_data(diag_elems),
            ["[REDACTED]", safe_diag_tok],
        )
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(diag_elems))),
            ["[REDACTED]", safe_diag_tok],
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(diag_elems)),
            f"[REDACTED]\n{safe_diag_tok}",
        )

    for big_diag_tok in (
        "WARNING",
        "EXCEPTION",
        "SIGKILL",
        "SIGTERM",
        "SIGUSR1",
        "EREMOTEIO",
    ):
      big_diag = json.dumps(
          pem_pad_rows
          + [
              "-----BEGIN RSA PRIVATE KEY-----",
              "MIIEowIBAAKCAQEA",
              big_diag_tok,
          ]
      )
      self.assertEqual(
          json.loads(scrub_sensitive_text(big_diag))[len(pem_pad_rows) :],
          ["[REDACTED]", big_diag_tok],
      )

    for red_frag in ("QUJD", "MIIEOWIBAA", "MIIBVQIBADANBGK", "EAAKCAQ"):
      with self.subTest(redacted_b64_not_errno=red_frag):
        frag_elems = ["-----BEGIN PRIVATE KEY-----", "MIIEOWIBAAKCAQ", red_frag]
        self.assertEqual(scrub_sensitive_data(frag_elems), ["[REDACTED]"])
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(frag_elems))),
            ["[REDACTED]"],
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(frag_elems)), "[REDACTED]"
        )
        self.assertEqual(
            json.loads(
                scrub_sensitive_text(json.dumps(pem_pad_rows + frag_elems))
            )[len(pem_pad_rows) :],
            ["[REDACTED]"],
        )

    # Short 1-3 char Base64 final tails when active body was seen vs tiny safe words.
    for tiny_tail, trail in (
        ("ABC", "INFO: done"),
        ("QUJ", "ERROR: CARD_EXPIRED"),
        ("AB", "ERROR: CARD_EXPIRED"),
        ("Q", "ERROR: CARD_EXPIRED"),
        ("x", "OK"),
    ):
      with self.subTest(pem_tiny_tail=tiny_tail):
        t_elems = [
            "-----BEGIN PRIVATE KEY-----",
            "MIIEOWIBAAKCAQ",
            tiny_tail,
            trail,
        ]
        self.assertEqual(scrub_sensitive_data(t_elems), ["[REDACTED]", trail])
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(t_elems))),
            ["[REDACTED]", trail],
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(t_elems)), f"[REDACTED]\n{trail}"
        )
        if tiny_tail in ("ABC", "x"):
          self.assertEqual(
              json.loads(
                  scrub_sensitive_text(json.dumps(pem_pad_rows + t_elems))
              )[len(pem_pad_rows) :],
              ["[REDACTED]", trail],
          )

    for digit_tail in ("1", "404", "500"):
      with self.subTest(pem_digit_tail=digit_tail):
        trail = "make: *** [deploy] Error 1"
        t_elems = [
            "-----BEGIN PRIVATE KEY-----",
            "MIIEOWIBAAKCAQ",
            digit_tail,
            trail,
        ]
        expected = ["[REDACTED]", digit_tail, trail]
        self.assertEqual(scrub_sensitive_data(t_elems), expected)
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(t_elems))), expected
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(t_elems)),
            f"[REDACTED]\n{digit_tail}\n{trail}",
        )
        self.assertEqual(
            json.loads(
                scrub_sensitive_text(json.dumps(pem_pad_rows + t_elems))
            )[len(pem_pad_rows) :],
            expected,
        )

    for digit_case, digit_elems, expected in (
        (
            "footer_led_multiline_element",
            [
                "-----BEGIN PRIVATE KEY-----",
                "MIIEOWIBAAKCAQ",
                "123",
                "-----END PRIV\nmake: Error 1",
            ],
            ["[REDACTED]\nmake: Error 1"],
        ),
        (
            "digit_at_end_of_begin_element",
            [
                "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQ\n404",
                "make: *** Error 1",
            ],
            ["[REDACTED]\n404", "make: *** Error 1"],
        ),
        (
            "blank_lines_before_digit_status",
            [
                "-----BEGIN PRIVATE KEY-----\n"
                "MIIEOWIBAAKCAQ\n\n\n404\n"
                "make: *** Error 1"
            ],
            ["[REDACTED]\n\n\n404\nmake: *** Error 1"],
        ),
    ):
      with self.subTest(pem_digit_element_shape=digit_case):
        self.assertEqual(scrub_sensitive_data(digit_elems), expected)
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(digit_elems))),
            expected,
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(digit_elems)),
            "\n".join(expected),
        )
        self.assertEqual(
            json.loads(
                scrub_sensitive_text(json.dumps(pem_pad_rows + digit_elems))
            )[len(pem_pad_rows) :],
            expected,
        )

    for digit_case, digit_elems in (
        (
            "truncated_end",
            [
                "-----BEGIN PRIVATE KEY-----",
                "MIIEOWIBAAKCAQ",
                "123",
                "-----END PRIV",
            ],
        ),
        (
            "blank_then_full_end",
            [
                "-----BEGIN PRIVATE KEY-----",
                "MIIEOWIBAAKCAQ",
                "12",
                "",
                "-----END PRIVATE KEY-----",
            ],
        ),
        (
            "single_digit_at_end",
            ["-----BEGIN PRIVATE KEY-----", "MIIEOWIBAAKCAQ", "7"],
        ),
        (
            "three_digits_at_end",
            ["-----BEGIN PRIVATE KEY-----", "MIIEOWIBAAKCAQ", "123"],
        ),
    ):
      with self.subTest(pem_digit_redacted=digit_case):
        self.assertEqual(scrub_sensitive_data(digit_elems), ["[REDACTED]"])
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps(digit_elems))),
            ["[REDACTED]"],
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(digit_elems)), "[REDACTED]"
        )
        self.assertEqual(
            json.loads(
                scrub_sensitive_text(json.dumps(pem_pad_rows + digit_elems))
            )[len(pem_pad_rows) :],
            ["[REDACTED]"],
        )

    embedded_digit_end = (
        "-----BEGIN PRIVATE KEY-----\n" "MIIEOWIBAAKCAQ\n7\n-----END RSA PRIV"
    )
    self.assertEqual(scrub_sensitive_data([embedded_digit_end]), ["[REDACTED]"])
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps([embedded_digit_end]))),
        ["[REDACTED]"],
    )
    self.assertEqual(scrub_sensitive_text(embedded_digit_end), "[REDACTED]")
    self.assertEqual(
        json.loads(
            scrub_sensitive_text(
                json.dumps(pem_pad_rows + [embedded_digit_end])
            )
        )[len(pem_pad_rows) :],
        ["[REDACTED]"],
    )

    tiny_with_end = [
        "-----BEGIN PRIVATE KEY-----",
        "MIIEOWIBAAKCAQ",
        "ABC",
        "-----END RSA",
        "INFO: done",
    ]
    self.assertEqual(
        scrub_sensitive_data(tiny_with_end), ["[REDACTED]", "INFO: done"]
    )
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps(tiny_with_end))),
        ["[REDACTED]", "INFO: done"],
    )
    self.assertEqual(
        scrub_sensitive_text("\n".join(tiny_with_end)), "[REDACTED]\nINFO: done"
    )
    self.assertEqual(
        json.loads(
            scrub_sensitive_text(json.dumps(pem_pad_rows + tiny_with_end))
        )[len(pem_pad_rows) :],
        ["[REDACTED]", "INFO: done"],
    )

    no_body_tiny = ["-----BEGIN PRIVATE KEY-----", "A", "INFO: done"]
    self.assertEqual(
        scrub_sensitive_data(no_body_tiny), ["[REDACTED]", "A", "INFO: done"]
    )
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps(no_body_tiny))),
        ["[REDACTED]", "A", "INFO: done"],
    )
    self.assertEqual(
        scrub_sensitive_text("\n".join(no_body_tiny)),
        "[REDACTED]\nA\nINFO: done",
    )

    for tiny_safe in (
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
    ):
      with self.subTest(tiny_safe_token=tiny_safe):
        safe_elems = [
            "-----BEGIN PRIVATE KEY-----",
            "MIIEOWIBAAKCAQ",
            tiny_safe,
        ]
        self.assertEqual(
            scrub_sensitive_data(safe_elems), ["[REDACTED]", tiny_safe]
        )
        self.assertEqual(
            scrub_sensitive_text("\n".join(safe_elems)),
            f"[REDACTED]\n{tiny_safe}",
        )

    self.assertEqual(
        scrub_sensitive_text(
            "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQ\n\nOK"
        ),
        "[REDACTED]\n\nOK",
    )
    self.assertEqual(
        scrub_sensitive_text(
            "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQ\nABC\n\nOK"
        ),
        "[REDACTED]\n\nOK",
    )
    end_trail = (
        "-----BEGIN PRIVATE KEY-----\nMIIEOWIBAAKCAQ\n-----END RSA\nINFO: done"
    )
    self.assertEqual(scrub_sensitive_text(end_trail), "[REDACTED]\nINFO: done")
    self.assertEqual(
        scrub_sensitive_data([end_trail]), ["[REDACTED]\nINFO: done"]
    )
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps([end_trail]))),
        ["[REDACTED]\nINFO: done"],
    )

    # 1-line lookahead on leading safe tokens before real PEM body or END footer.
    for lead_tok in ("CONTINUE", "RETRY"):
      for pem_next in ("MIIEpAIBAAKCAQEA0123456789abcdef", "-----END RSA"):
        with self.subTest(leading_safe=lead_tok, followed_by=pem_next):
          lk_elems = [
              "-----BEGIN PRIVATE KEY-----",
              lead_tok,
              pem_next,
              "INFO: done",
          ]
          self.assertEqual(
              scrub_sensitive_data(lk_elems), ["[REDACTED]", "INFO: done"]
          )
          self.assertEqual(
              json.loads(scrub_sensitive_text(json.dumps(lk_elems))),
              ["[REDACTED]", "INFO: done"],
          )
          self.assertEqual(
              scrub_sensitive_text("\n".join(lk_elems)),
              "[REDACTED]\nINFO: done",
          )
          if pem_next.startswith("MIIE"):
            self.assertEqual(
                json.loads(
                    scrub_sensitive_text(json.dumps(pem_pad_rows + lk_elems))
                )[len(pem_pad_rows) :],
                ["[REDACTED]", "INFO: done"],
            )

    not_pem_after_safe = [
        "-----BEGIN PRIVATE KEY-----",
        "CONTINUE",
        "ERROR: done",
    ]
    self.assertEqual(
        scrub_sensitive_data(not_pem_after_safe),
        ["[REDACTED]", "CONTINUE", "ERROR: done"],
    )
    self.assertEqual(
        json.loads(scrub_sensitive_text(json.dumps(not_pem_after_safe))),
        ["[REDACTED]", "CONTINUE", "ERROR: done"],
    )
    self.assertEqual(
        scrub_sensitive_text("\n".join(not_pem_after_safe)),
        "[REDACTED]\nCONTINUE\nERROR: done",
    )

    # Unbounded validated JWS signatures (<jwt>-1 glued suffix + 1,366-char RSA-8192).
    sig_43 = "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    jws_glued_base = f'{hdr_hs}.{_b64u(json.dumps({"sub": "u1"}))}.{sig_43}'
    hdr_rs = _b64u(json.dumps({"alg": "RS256"}))
    jws_8192 = f'{hdr_rs}.{_b64u(json.dumps({"sub": "u8k"}))}.{"A" * 1366}'
    for jwt_raw, jwt_exp in (
        (f"seen {jws_glued_base}-1 here", "seen [REDACTED] here"),
        (
            f"file {jws_glued_base}-1.json.gz ok",
            "file [REDACTED].json.gz ok",
        ),
        (f"file {jws_glued_base}-1.txt ok", "file [REDACTED].txt ok"),
        (f"rsa {jws_8192} ok", "rsa [REDACTED] ok"),
        (f"rsa {jws_8192}-1 ok", "rsa [REDACTED] ok"),
        (f"none {jws_none} ok", "none [REDACTED] ok"),
        (f"jwe {jwe_tok} ok", "jwe [REDACTED] ok"),
        ("eyJmb28iOjF9.eyJiYXIiOjJ9.sig-1", "eyJmb28iOjF9.eyJiYXIiOjJ9.sig-1"),
        ("v1.2.3 com.google.cloud.v1", "v1.2.3 com.google.cloud.v1"),
    ):
      with self.subTest(jwt_unbounded=jwt_raw[:28]):
        self.assertEqual(scrub_sensitive_text(jwt_raw), jwt_exp)
        self.assertEqual(
            json.loads(scrub_sensitive_text(json.dumps({"log": jwt_raw})))[
                "log"
            ],
            jwt_exp,
        )

    jwt_bad_25k = (
        f'{hdr_hs}.{_b64u(json.dumps({"sub": "u1"}))}.{"A" * 25_000}==='
    )
    jwt_bad_100k = (
        f'{hdr_hs}.{_b64u(json.dumps({"sub": "u1"}))}.{"A" * 100_000}==='
    )
    _, dt_jwt_25k = _timed_scrub_median_sec(scrub_sensitive_text, jwt_bad_25k)
    _, dt_jwt_100k = _timed_scrub_median_sec(scrub_sensitive_text, jwt_bad_100k)
    self.assertLess(dt_jwt_100k, 2.5)
    self.assertLess(dt_jwt_100k / max(dt_jwt_25k, 0.01), 6.0)

    # O(N) scaling across chained PEM arrays, inline unclosed floods, and complete blocks.
    def _run_seq_data(elems: list[str]) -> str:
      res = scrub_sensitive_data(elems)
      self.assertFalse(any("QUJDREVG" in str(x) for x in res))
      return ""

    for scale_label, n_sm, n_lg, mk_payload, is_seq in (
        (
            "seq_chained_trunc_8k_32k",
            8000,
            32000,
            lambda n: ["-----BEGIN PRIVATE KEY-----"]
            + ["QUJDREVG\n-----BEGIN PRIVATE KEY-----"] * n,
            True,
        ),
        (
            "arr_chained_trunc_4k_16k",
            4000,
            16000,
            lambda n: json.dumps(
                ["-----BEGIN PRIVATE KEY-----"]
                + ["QUJDREVG\n-----BEGIN PRIVATE KEY-----"] * n
            ),
            False,
        ),
        (
            "seq_end_then_begin_8k_32k",
            8000,
            32000,
            lambda n: ["-----BEGIN PRIVATE KEY-----"]
            + ["-----END PRIVATE KEY----- -----BEGIN PRIVATE KEY-----"] * n,
            True,
        ),
        (
            "arr_end_then_begin_8k_32k",
            8000,
            32000,
            lambda n: json.dumps(
                ["-----BEGIN PRIVATE KEY-----"]
                + ["-----END PRIVATE KEY----- -----BEGIN PRIVATE KEY-----"] * n
            ),
            False,
        ),
        (
            "inline_unclosed_text_8k_32k",
            8000,
            32000,
            lambda n: "-----BEGIN PRIVATE KEY-----\n"
            + ("QUJDREVG\n-----BEGIN PRIVATE KEY-----\n" * n),
            False,
        ),
        (
            "inline_unclosed_seq_8k_32k",
            8000,
            32000,
            lambda n: [
                "-----BEGIN PRIVATE KEY-----\n"
                + ("QUJDREVG\n-----BEGIN PRIVATE KEY-----\n" * n)
            ],
            True,
        ),
        (
            "inline_unclosed_arr_8k_32k",
            8000,
            32000,
            lambda n: json.dumps(
                [
                    "-----BEGIN PRIVATE KEY-----\n"
                    + ("QUJDREVG\n-----BEGIN PRIVATE KEY-----\n" * n)
                ]
            ),
            False,
        ),
        (
            "unclosed_begin_with_cert_end_8k_32k",
            8000,
            32000,
            lambda n: ("-----BEGIN PRIVATE KEY-----\nQUJDREVG\n" * n)
            + "-----END CERTIFICATE-----",
            False,
        ),
        (
            "complete_pem_pairs_8k_32k",
            8000,
            32000,
            lambda n: "-----BEGIN PRIVATE KEY-----\nQUJDREVG\n-----END PRIVATE KEY-----\n"
            * n,
            False,
        ),
    ):
      with self.subTest(pem_linear_scaling=scale_label):
        p_sm = mk_payload(n_sm)
        p_lg = mk_payload(n_lg)
        if is_seq:
          _, dt_sm = _timed_scrub_median_sec(
              lambda _x, p=p_sm: _run_seq_data(p), ""
          )
          _, dt_lg = _timed_scrub_median_sec(
              lambda _x, p=p_lg: _run_seq_data(p), ""
          )
        else:
          out_sm, dt_sm = _timed_scrub_median_sec(scrub_sensitive_text, p_sm)
          out_lg, dt_lg = _timed_scrub_median_sec(scrub_sensitive_text, p_lg)
          self.assertNotIn("QUJDREVG", out_sm)
          self.assertNotIn("QUJDREVG", out_lg)
          if "cert_end" in scale_label:
            self.assertIn("-----END CERTIFICATE-----", out_lg)
        self.assertLess(dt_lg, 2.5)
        self.assertLess(dt_lg / max(dt_sm, 0.01), 6.0)


if __name__ == "__main__":
  unittest.main()
