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

"""Tests for the drainer packaging — envelope I/O, grouping, dead-letter,
and packaged-module invocability. Network I/O against BigQuery is covered
by the gated smoke tests, not this file.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from bigquery_agent_analytics_tracing._utils import ensure_private_dir
from bigquery_agent_analytics_tracing._writer_identity import DEFAULT_WRITER_LABEL
from bigquery_agent_analytics_tracing.config import BQAAConfig
from bigquery_agent_analytics_tracing.drain import _drain_once
from bigquery_agent_analytics_tracing.drain import _Envelope
from bigquery_agent_analytics_tracing.drain import _group_envelopes
from bigquery_agent_analytics_tracing.drain import _list_pending
from bigquery_agent_analytics_tracing.drain import _read_envelope


def _write_envelope(spool: Path, name: str, config: dict, row: dict) -> Path:
  spool.mkdir(parents=True, exist_ok=True)
  path = spool / name
  path.write_text(
      json.dumps({"config": config, "row": row}, sort_keys=True),
      encoding="utf-8",
  )
  return path


def test_list_pending_returns_only_event_files(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    (spool.path / "event-1.json").write_text("{}")
    (spool.path / "event-2.json").write_text("{}")
    (spool.path / "other.json").write_text("{}")
    (spool.path / ".drainer.pid").write_text("123")

    pending = _list_pending(spool)

  assert pending == ["event-1.json", "event-2.json"]


def test_drain_once_creates_an_absent_spool_and_finds_nothing(tmp_path):
  spool = tmp_path / "missing"
  config = BQAAConfig(
      project_id="p",
      dataset="d",
      spool_dir=str(spool),
      log_file=str(tmp_path / "bqaa.log"),
  )

  assert asyncio.run(_drain_once(config, use_storage_api=False)) == 0
  assert spool.is_dir()


def test_read_envelope_parses_valid_json(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    _write_envelope(
        spool.path,
        "event-ok.json",
        config={"project_id": "p", "dataset": "d", "table": "t"},
        row={"event_type": "STATE_DELTA"},
    )

    envelope = _read_envelope(spool, "event-ok.json")

  assert envelope is not None
  assert envelope.config_dict["project_id"] == "p"
  assert envelope.row["event_type"] == "STATE_DELTA"


def test_read_envelope_quarantines_corrupt_json(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    corrupt = spool.path / "event-bad.json"
    corrupt.write_text("not json {{{")

    result = _read_envelope(spool, "event-bad.json")

  assert result is None
  assert not corrupt.exists()
  dead_letter = tmp_path / "spool" / "dead-letter"
  dead = list(dead_letter.glob("event-bad.corrupt-json.json"))
  assert len(dead) == 1


def test_read_envelope_quarantines_non_dict_envelope(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    poison = spool.path / "event-poison.json"
    poison.write_text("[]")

    result = _read_envelope(spool, "event-poison.json")

  assert result is None
  assert not poison.exists()
  dead_letter = tmp_path / "spool" / "dead-letter"
  dead = list(dead_letter.glob("event-poison.invalid-envelope.json"))
  assert len(dead) == 1


def test_read_envelope_quarantines_non_dict_config(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    poison = spool.path / "event-poison.json"
    poison.write_text(
        json.dumps({"config": ["p"], "row": {"event_type": "STATE_DELTA"}})
    )

    result = _read_envelope(spool, "event-poison.json")

  assert result is None
  assert not poison.exists()
  dead_letter = tmp_path / "spool" / "dead-letter"
  dead = list(dead_letter.glob("event-poison.invalid-envelope.json"))
  assert len(dead) == 1


def test_read_envelope_quarantines_non_dict_row(tmp_path):
  with ensure_private_dir(tmp_path / "spool") as spool:
    poison = spool.path / "event-poison.json"
    poison.write_text(
        json.dumps(
            {
                "config": {"project_id": "p", "dataset": "d", "table": "t"},
                "row": ["STATE_DELTA"],
            }
        )
    )

    result = _read_envelope(spool, "event-poison.json")

  assert result is None
  assert not poison.exists()
  dead_letter = tmp_path / "spool" / "dead-letter"
  dead = list(dead_letter.glob("event-poison.invalid-envelope.json"))
  assert len(dead) == 1


@pytest.mark.parametrize(
    "content,reason",
    [
        (b"\xff\xfe{}", "corrupt-json"),  # non-UTF-8 bytes
        # Over-deep: 1_000_000 reliably raises RecursionError on
        # 3.10-3.14 (3.14 C recursion is stack-bounded, so 10_000 parses).
        pytest.param(
            ("[" * 1_000_000 + "]" * 1_000_000).encode(),
            "corrupt-json",
            id="deep-json",
        ),
        pytest.param(
            b'{"config": {}, "row": {"n": ' + b"1" * 5000 + b"}}",
            "corrupt-json",
            id="huge-int",
            marks=pytest.mark.skipif(
                getattr(sys, "get_int_max_str_digits", lambda: 0)() == 0,
                reason="int digit limit disabled (PYTHONINTMAXSTRDIGITS=0)",
            ),
        ),
        (b"null", "invalid-envelope"),
        (b'"x"', "invalid-envelope"),
        (b"123", "invalid-envelope"),
        (
            json.dumps({"config": {"project_id": ["p"]}, "row": {}}).encode(),
            "invalid-envelope",
        ),
        (
            json.dumps(
                {"config": {"writer_label": {"a": 1}}, "row": {}}
            ).encode(),
            "invalid-envelope",
        ),
    ],
)
def test_read_envelope_quarantines_malformed_entries(tmp_path, content, reason):
  with ensure_private_dir(tmp_path / "spool") as spool:
    poison = spool.path / "event-poison.json"
    poison.write_bytes(content)

    result = _read_envelope(spool, "event-poison.json")

  assert result is None
  assert not poison.exists()
  dead = list(
      (tmp_path / "spool" / "dead-letter").glob(f"event-poison.{reason}.json")
  )
  assert len(dead) == 1


@pytest.mark.parametrize(
    "content",
    ["{}", '{"config": null, "row": null}', '{"config": {}, "row": {}}'],
)
def test_read_envelope_none_or_omitted_config_row_fallback(tmp_path, content):
  with ensure_private_dir(tmp_path / "spool") as spool:
    (spool.path / "event-ok.json").write_text(content)

    envelope = _read_envelope(spool, "event-ok.json")

  assert envelope is not None
  assert envelope.config_dict == {}
  assert envelope.row == {}


def test_drain_once_drains_valid_envelope_behind_poison(tmp_path, monkeypatch):
  from bigquery_agent_analytics_tracing import drain

  spool_dir = tmp_path / "spool"
  with ensure_private_dir(spool_dir) as spool:
    (spool.path / "event-0001.json").write_text("[]")
    _write_envelope(
        spool.path,
        "event-0002.json",
        config={"project_id": "p", "dataset": "d", "table": "t"},
        row={"event_type": "STATE_DELTA"},
    )

  written = []

  def _fake_write(**kwargs):
    written.extend(kwargs["rows"])
    return True

  monkeypatch.setattr(drain, "_write_batch_insert_rows_json", _fake_write)
  config = BQAAConfig(
      project_id="p",
      dataset="d",
      spool_dir=str(spool_dir),
      log_file=str(tmp_path / "bqaa.log"),
  )

  assert asyncio.run(_drain_once(config, use_storage_api=False)) == 1
  assert written == [{"event_type": "STATE_DELTA"}]
  assert not (spool_dir / "event-0001.json").exists()
  assert not (spool_dir / "event-0002.json").exists()
  dead = list(
      (spool_dir / "dead-letter").glob("event-0001.invalid-envelope.json")
  )
  assert len(dead) == 1
  log_text = (tmp_path / "bqaa.log").read_text(encoding="utf-8")
  assert "quarantined event-0001.json (invalid-envelope)" in log_text


def test_drain_once_read_oserror_skips_and_drains_valid_behind(
    tmp_path, monkeypatch
):
  from bigquery_agent_analytics_tracing import drain

  spool_dir = tmp_path / "spool"
  with ensure_private_dir(spool_dir) as spool:
    _write_envelope(
        spool.path,
        "event-0001.json",
        config={"project_id": "p", "dataset": "d", "table": "t"},
        row={"event_type": "UNREADABLE"},
    )
    _write_envelope(
        spool.path,
        "event-0002.json",
        config={"project_id": "p", "dataset": "d", "table": "t"},
        row={"event_type": "STATE_DELTA"},
    )

  real_fdopen = os.fdopen
  calls = {"n": 0}

  class _Unreadable:

    def __init__(self, fd):
      self._fd = fd

    def __enter__(self):
      return self

    def __exit__(self, *exc):
      os.close(self._fd)
      return False

    def read(self, *args):
      raise OSError(errno.EIO, "simulated read error")

  def _fdopen(fd, *args, **kwargs):
    calls["n"] += 1
    if calls["n"] == 1:
      return _Unreadable(fd)
    return real_fdopen(fd, *args, **kwargs)

  monkeypatch.setattr(drain.os, "fdopen", _fdopen)

  written = []

  def _fake_write(**kwargs):
    written.extend(kwargs["rows"])
    return True

  monkeypatch.setattr(drain, "_write_batch_insert_rows_json", _fake_write)
  config = BQAAConfig(
      project_id="p",
      dataset="d",
      spool_dir=str(spool_dir),
      log_file=str(tmp_path / "bqaa.log"),
  )

  assert asyncio.run(_drain_once(config, use_storage_api=False)) == 1
  assert written == [{"event_type": "STATE_DELTA"}]
  # Skipped, not quarantined/deleted: a later pass can retry it.
  assert (spool_dir / "event-0001.json").exists()
  assert not (spool_dir / "event-0002.json").exists()


def test_group_envelopes_keys_by_destination_and_writer_label():
  envelopes = [
      _Envelope(
          path=Path("a"),
          config_dict={
              "project_id": "p1",
              "dataset": "d",
              "table": "t",
              "writer_label": "label-a/1.0",
          },
          row={},
      ),
      _Envelope(
          path=Path("b"),
          config_dict={
              "project_id": "p1",
              "dataset": "d",
              "table": "t",
              "writer_label": "label-a/1.0",
          },
          row={},
      ),
      _Envelope(
          path=Path("c"),
          config_dict={
              "project_id": "p2",
              "dataset": "d",
              "table": "t",
              "writer_label": "label-b/1.0",
          },
          row={},
      ),
  ]

  grouped = _group_envelopes(envelopes)

  assert len(grouped) == 2
  group_sizes = sorted(len(v) for v in grouped.values())
  assert group_sizes == [1, 2]


def test_group_envelopes_falls_back_to_default_writer_label():
  envelope = _Envelope(
      path=Path("a"),
      config_dict={
          "project_id": "p",
          "dataset": "d",
          "table": "t",
          # No writer_label — fallback should kick in.
      },
      row={},
  )

  grouped = _group_envelopes([envelope])

  key = next(iter(grouped))
  # writer_label is the 5th element of the tuple key.
  assert key[4] == DEFAULT_WRITER_LABEL


def test_group_envelopes_honors_per_envelope_auto_create_flags():
  envelopes = [
      _Envelope(
          path=Path("a"),
          config_dict={
              "project_id": "p",
              "dataset": "d",
              "table": "t",
              "auto_create_table": True,
              "auto_create_dataset": False,
          },
          row={},
      ),
      _Envelope(
          path=Path("b"),
          config_dict={
              "project_id": "p",
              "dataset": "d",
              "table": "t",
              "auto_create_table": False,
              "auto_create_dataset": True,
          },
          row={},
      ),
  ]

  grouped = _group_envelopes(envelopes)

  assert len(grouped) == 2, (
      "differing auto-create policies must land in separate groups so the"
      " fallback path honors each producer's intent"
  )


def test_drain_module_is_invocable_as_python_m(tmp_path):
  """The packaged-module spawn (-m bigquery_agent_analytics_tracing.drain)
  is the canonical wheel-install invocation. With dry_run=true the drainer
  exits 0 immediately without touching BigQuery."""
  src_root = Path(__file__).resolve().parents[1] / "src"
  env = {
      "PYTHONPATH": str(src_root),
      "BQAA_DRY_RUN": "true",
      "BQAA_SPOOL_DIR": str(tmp_path / "spool"),
      "BQAA_LOG_FILE": str(tmp_path / "bqaa.log"),
      "PATH": "/usr/bin:/bin",
  }
  result = subprocess.run(
      [sys.executable, "-m", "bigquery_agent_analytics_tracing.drain"],
      env=env,
      capture_output=True,
      text=True,
      timeout=15,
  )
  assert (
      result.returncode == 0
  ), f"stdout={result.stdout!r} stderr={result.stderr!r}"


def test_pythonpath_invocation_works_for_vendored_plugin(tmp_path):
  """Same as above, but uses the PYTHONPATH-based path that the vendored
  Claude plugin will use (no wheel install required on BQAA_PYTHON)."""
  # Simulate a vendored plugin: copy the package source to a fresh dir
  # outside any installed site-packages and verify -m still works with
  # only PYTHONPATH pointing at it.
  import shutil

  src_root = Path(__file__).resolve().parents[1] / "src"
  vendor_dir = tmp_path / "vendored"
  shutil.copytree(src_root, vendor_dir)

  env = {
      "PYTHONPATH": str(vendor_dir),
      "BQAA_DRY_RUN": "true",
      "BQAA_SPOOL_DIR": str(tmp_path / "spool"),
      "BQAA_LOG_FILE": str(tmp_path / "bqaa.log"),
      "PATH": "/usr/bin:/bin",
  }
  result = subprocess.run(
      [sys.executable, "-m", "bigquery_agent_analytics_tracing.drain"],
      env=env,
      capture_output=True,
      text=True,
      timeout=15,
  )
  assert (
      result.returncode == 0
  ), f"stdout={result.stdout!r} stderr={result.stderr!r}"


def test_row_to_arrow_dict_serializes_structured_part_attributes():
  """part_attributes is pa.string() in the Arrow schema. Structured values
  must be JSON-serialized so PyArrow can pack the batch."""
  from bigquery_agent_analytics_tracing.drain import _row_to_arrow_dict

  row = {
      "timestamp": "2026-05-22T00:00:00.000000Z",
      "event_type": "STATE_DELTA",
      "content_parts": [
          {
              "mime_type": "text/plain",
              "uri": None,
              "object_ref": None,
              "text": "hi",
              "part_index": 0,
              "part_attributes": {"lang": "en", "confidence": 0.9},
              "storage_mode": "INLINE",
          },
          {
              "mime_type": "text/plain",
              "uri": None,
              "object_ref": None,
              "text": "raw",
              "part_index": 1,
              "part_attributes": "already-string",
              "storage_mode": "INLINE",
          },
      ],
  }

  arrow = _row_to_arrow_dict(row)

  assert isinstance(arrow["content_parts"][0]["part_attributes"], str)
  assert json.loads(arrow["content_parts"][0]["part_attributes"]) == {
      "confidence": 0.9,
      "lang": "en",
  }
  assert arrow["content_parts"][1]["part_attributes"] == "already-string"


@pytest.mark.skipif(
    not Path("/tmp").exists(), reason="POSIX-only spool path test"
)
def test_envelope_dataclass_round_trip(tmp_path):
  spool = ensure_private_dir(tmp_path / "spool")
  path = _write_envelope(
      spool.path,
      "event-rt.json",
      config={
          "project_id": "p",
          "dataset": "d",
          "table": "t",
          "location": "US",
          "writer_label": "rt/1.0",
          "auto_create_table": True,
          "auto_create_dataset": False,
      },
      row={
          "event_type": "STATE_DELTA",
          "content": '{"x":1}',
          "attributes": '{"writer":{"plugin":"p"}}',
      },
  )

  envelope = _read_envelope(spool, "event-rt.json")
  spool.close()

  assert envelope is not None
  assert envelope.path == path
  assert envelope.config_dict["location"] == "US"
  assert envelope.row["content"] == '{"x":1}'


# ---------------------------------------------------------------------------
# Malformed BQAA_* settings at drainer entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["SYNTHETIC_SECRET_549", "0", "nan"], ids=["bad", "zero", "nan"]
)
def test_drainer_module_reports_invalid_config_without_traceback(
    tmp_path, value
):
  """``python -m ...drain`` used to load its config outside the error
  guard, so a bad setting exited 1 with a traceback. It still exits 1, but
  with one line naming the variable (not the value) on stderr and in the
  log."""
  src_root = Path(__file__).resolve().parents[1] / "src"
  log = tmp_path / "drain.log"
  env = {
      "PYTHONPATH": str(src_root),
      "PATH": "/usr/bin:/bin",
      "HOME": str(tmp_path),
      "BQAA_PROJECT_ID": "synthetic-project",
      "BQAA_DATASET": "synthetic_dataset",
      "BQAA_DRAIN_POLL_SECONDS": value,
      "BQAA_LOG_FILE": str(log),
      "BQAA_STATE_DIR": str(tmp_path / "state"),
      "BQAA_SPOOL_DIR": str(tmp_path / "spool"),
  }
  result = subprocess.run(
      [sys.executable, "-m", "bigquery_agent_analytics_tracing.drain"],
      env=env,
      capture_output=True,
      text=True,
      timeout=15,
  )
  assert result.returncode == 1
  assert "Traceback" not in result.stderr
  expected = (
      "DRAINER invalid BQAA configuration: BQAA_DRAIN_POLL_SECONDS must be"
  )
  assert expected in result.stderr
  assert expected in log.read_text()
  assert "SYNTHETIC_SECRET_549" not in result.stderr
  assert "SYNTHETIC_SECRET_549" not in log.read_text()
