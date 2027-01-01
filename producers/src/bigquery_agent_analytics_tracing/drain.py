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

"""Background drainer for the BQAA spool.

The drainer is launched as a detached subprocess by the logger (see
``_ensure_drainer`` in ``logger.py``). Its job is to take BQAA rows that
the producer spooled to disk and write them to BigQuery without blocking
the host agent.

Design choices:

- Single drainer per spool dir, enforced by an exclusive ``fcntl.flock`` on
  ``.drainer.pid``. New producer fires that try to spawn a drainer no-op
  out immediately if the lock is held.
- Writes use the BigQuery Storage Write API via ``BigQueryWriteAsyncClient``
  + PyArrow batches when both libraries are importable. Matches the ADK
  BQAA plugin and avoids streaming-insert quotas.
- When the Storage Write client or PyArrow are not available, falls back to
  ``bigquery.Client.insert_rows_json``. Same row contents in either path.
- Retries transient failures with exponential backoff.
- Rows that exhaust retries or hit non-retryable errors are moved to
  ``dead-letter/`` so they can be inspected and replayed.
- Drainer exits after ``BQAA_DRAIN_IDLE_SECONDS`` of empty polling; the
  next producer fire spawns a fresh one.

Invocation: ``python -m bigquery_agent_analytics_tracing.drain``. Plugin
runtimes that vendor the package source without installing the wheel must
either prepend the vendored package root to ``PYTHONPATH`` on the spawned
drainer's environment, or ship a small wrapper script that performs the
``sys.path`` insert and calls ``main()`` directly.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import fcntl
import fnmatch
import json
import os
from pathlib import Path
import random
import sys
import time
import traceback
from typing import Any, Iterator

# Storage Write API channels share gRPC state across forks; matches ADK
# plugin behavior and keeps the channel safe if the host agent forks us.
os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "1")

from ._utils import ensure_private_dir  # noqa: E402  (after env tweak)
from ._utils import log_to_file  # noqa: E402
from ._utils import PrivateDir  # noqa: E402
from ._writer_identity import DEFAULT_WRITER_LABEL  # noqa: E402
from .config import BQAAConfig  # noqa: E402
from .config import DEFAULT_LOG_FILE  # noqa: E402
from .config import DEFAULT_STATE_DIR  # noqa: E402
from .schema import bq_schema  # noqa: E402


@dataclass
class _RetryConfig:
  max_retries: int = 3
  initial_delay: float = 1.0
  multiplier: float = 2.0
  max_delay: float = 10.0


@dataclass
class _Envelope:
  path: Path
  config_dict: dict[str, Any]
  row: dict[str, Any]


class _SkippedEnvelope(Exception):
  """A spooled entry that is not a regular file we own.

  Left in place and never uploaded: its destination, which the drainer
  would write to with this user's credentials, cannot be trusted.
  """


# Entries already reported as skipped: each is logged once per drainer.
_reported_skips: set[str] = set()


@contextlib.contextmanager
def _try_acquire_pidfile(pidfile: Path) -> Iterator[int | None]:
  """Acquire the drainer pidfile non-blockingly. Yields None if held."""
  with ensure_private_dir(pidfile.parent) as directory:
    fd = directory.open(pidfile.name, os.O_CREAT | os.O_RDWR)
  try:
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      yield None
      return
    try:
      os.ftruncate(fd, 0)
      os.write(fd, str(os.getpid()).encode())
      os.fsync(fd)
    except OSError:
      pass
    try:
      yield fd
    finally:
      try:
        fcntl.flock(fd, fcntl.LOCK_UN)
      except OSError:
        pass
  finally:
    try:
      os.close(fd)
    except OSError:
      pass


def _list_pending(spool: PrivateDir) -> list[str]:
  """Envelope names, oldest first. ``_read_envelope`` vets each one."""
  names = spool.names()
  return sorted(n for n in names if fnmatch.fnmatchcase(n, "event-*.json"))


def _read_envelope(
    spool: PrivateDir,
    name: str,
    quarantined: list[tuple[str, str]] | None = None,
) -> _Envelope | None:
  """Parse one envelope; None if it vanished or was invalid (dead-lettered).

  Raises ``_SkippedEnvelope`` unless it is a regular file that we own.
  Quarantined entries are appended to ``quarantined`` as
  ``(name, reason)`` when a list is given, so the caller can log them.
  """

  def _dead_letter(reason: str) -> None:
    if _quarantine(spool, name, reason=reason) and quarantined is not None:
      quarantined.append((name, reason))

  try:
    fd = spool.open(name, os.O_RDONLY)
  except FileNotFoundError:
    return None
  except OSError as exc:  # A symlink, or not a regular file of ours.
    raise _SkippedEnvelope(f"{spool.path / name}: {exc}") from exc
  try:
    with os.fdopen(fd, encoding="utf-8") as handle:
      data = json.load(handle)
  except OSError as exc:  # Read error (EIO/ESTALE) on an opened file.
    raise _SkippedEnvelope(f"{spool.path / name}: {exc}") from exc
  except (ValueError, RecursionError):
    # Corrupt spool entry — dead-letter and move on. ValueError covers
    # JSONDecodeError, UnicodeDecodeError (non-UTF-8 bytes), and the
    # int-max-str-digits limit; RecursionError covers over-deep JSON.
    _dead_letter("corrupt-json")
    return None
  # Valid JSON, wrong shape: dead-letter like corrupt JSON. Left in
  # place it would crash every respawned drainer (oldest first) and
  # block every valid event behind it.
  if not isinstance(data, dict):
    _dead_letter("invalid-envelope")
    return None
  config_dict = data.get("config")
  row = data.get("row")
  if (config_dict is not None and not isinstance(config_dict, dict)) or (
      row is not None and not isinstance(row, dict)
  ):
    _dead_letter("invalid-envelope")
    return None
  # Destination fields become dict keys in _group_envelopes; a non-str
  # value (e.g. a list) is unhashable and would wedge every respawn.
  for field in ("project_id", "dataset", "table", "location", "writer_label"):
    value = (config_dict or {}).get(field)
    if value is not None and not isinstance(value, str):
      _dead_letter("invalid-envelope")
      return None
  return _Envelope(
      path=spool.path / name,
      config_dict=config_dict or {},
      row=row or {},
  )


def _group_envelopes(
    envelopes: list[_Envelope],
) -> dict[tuple, list[_Envelope]]:
  """Group by destination table + writer label + auto-create policy.

  The writer label is part of the key so a single drainer process can
  serve envelopes from differently-labeled deployments without bleeding
  their ``AppendRowsRequest.trace_id`` values together. Auto-create flags
  are part of the key so the fallback path honors each producer's policy
  instead of clobbering it with hard-coded defaults.
  """
  grouped: dict[tuple, list[_Envelope]] = {}
  for env in envelopes:
    cfg = env.config_dict
    auto_create_table = cfg.get("auto_create_table")
    auto_create_dataset = cfg.get("auto_create_dataset")
    key = (
        cfg.get("project_id"),
        cfg.get("dataset"),
        cfg.get("table"),
        cfg.get("location"),
        cfg.get("writer_label") or DEFAULT_WRITER_LABEL,
        True if auto_create_table is None else bool(auto_create_table),
        False if auto_create_dataset is None else bool(auto_create_dataset),
    )
    grouped.setdefault(key, []).append(env)
  return grouped


def _quarantine(spool: PrivateDir, name: str, reason: str) -> bool:
  """Move ``name`` to dead-letter/; True only if the move happened."""
  with spool.subdir("dead-letter") as dead:
    try:
      spool.replace(name, f"{Path(name).stem}.{reason}.json", dead)
    except (FileNotFoundError, OSError):
      return False
  return True


# ---------------------------------------------------------------------------
# Storage Write API path
# ---------------------------------------------------------------------------


def _storage_write_available() -> bool:
  try:
    from google.cloud.bigquery_storage_v1 import types as _types  # noqa: F401
    from google.cloud.bigquery_storage_v1.services.big_query_write.async_client import BigQueryWriteAsyncClient  # noqa: F401
    import pyarrow  # noqa: F401
  except Exception:
    return False
  return True


def _arrow_schema():
  import pyarrow as pa

  object_ref_type = pa.struct(
      [
          pa.field("uri", pa.string()),
          pa.field("version", pa.string()),
          pa.field("authorizer", pa.string()),
          pa.field("details", pa.string()),
      ]
  )
  content_part_type = pa.struct(
      [
          pa.field("mime_type", pa.string()),
          pa.field("uri", pa.string()),
          pa.field("object_ref", object_ref_type),
          pa.field("text", pa.string()),
          pa.field("part_index", pa.int64()),
          pa.field("part_attributes", pa.string()),
          pa.field("storage_mode", pa.string()),
      ]
  )
  return pa.schema(
      [
          pa.field("timestamp", pa.timestamp("us", tz="UTC"), nullable=False),
          pa.field("event_type", pa.string()),
          pa.field("agent", pa.string()),
          pa.field("session_id", pa.string()),
          pa.field("invocation_id", pa.string()),
          pa.field("user_id", pa.string()),
          pa.field("trace_id", pa.string()),
          pa.field("span_id", pa.string()),
          pa.field("parent_span_id", pa.string()),
          pa.field("content", pa.string()),
          pa.field("content_parts", pa.list_(content_part_type)),
          pa.field("attributes", pa.string()),
          pa.field("latency_ms", pa.string()),
          pa.field("status", pa.string()),
          pa.field("error_message", pa.string()),
          pa.field("is_truncated", pa.bool_()),
      ]
  )


def _row_to_arrow_dict(row: dict[str, Any]) -> dict[str, Any]:
  """Adapt a spooled row to the Arrow column shape."""
  from datetime import datetime
  from datetime import timezone

  ts_raw = row.get("timestamp")
  if isinstance(ts_raw, str):
    try:
      ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
    except ValueError:
      ts = datetime.now(timezone.utc)
  elif isinstance(ts_raw, datetime):
    ts = ts_raw
  else:
    ts = datetime.now(timezone.utc)
  if ts.tzinfo is None:
    ts = ts.replace(tzinfo=timezone.utc)

  parts = []
  for part in row.get("content_parts") or []:
    ref = part.get("object_ref")
    if isinstance(ref, dict):
      details = ref.get("details")
      if details is not None and not isinstance(details, str):
        ref = dict(ref)
        ref["details"] = json.dumps(details, sort_keys=True)
    # part_attributes is declared as pa.string() in the Arrow schema;
    # match the insert_rows_json path by serializing structured values.
    part_attrs = part.get("part_attributes")
    if part_attrs is not None and not isinstance(part_attrs, str):
      part_attrs = json.dumps(part_attrs, sort_keys=True)
    parts.append(
        {
            "mime_type": part.get("mime_type"),
            "uri": part.get("uri"),
            "object_ref": ref,
            "text": part.get("text"),
            "part_index": part.get("part_index"),
            "part_attributes": part_attrs,
            "storage_mode": part.get("storage_mode"),
        }
    )

  def _as_json(value: Any) -> str | None:
    if value is None:
      return None
    if isinstance(value, str):
      return value
    return json.dumps(value, sort_keys=True, default=str)

  return {
      "timestamp": ts,
      "event_type": row.get("event_type"),
      "agent": row.get("agent"),
      "session_id": row.get("session_id"),
      "invocation_id": row.get("invocation_id"),
      "user_id": row.get("user_id"),
      "trace_id": row.get("trace_id"),
      "span_id": row.get("span_id"),
      "parent_span_id": row.get("parent_span_id"),
      "content": _as_json(row.get("content")),
      "content_parts": parts,
      "attributes": _as_json(row.get("attributes")),
      "latency_ms": _as_json(row.get("latency_ms")),
      "status": row.get("status"),
      "error_message": row.get("error_message"),
      "is_truncated": bool(row.get("is_truncated")),
  }


async def _write_batch_storage_api(
    *,
    project: str,
    dataset: str,
    table: str,
    location: str | None,
    rows: list[dict[str, Any]],
    retry: _RetryConfig,
    config: BQAAConfig,
    writer_label: str,
) -> bool:
  """Write a batch via the Storage Write API. Returns True on success."""
  from google.api_core.exceptions import InternalServerError
  from google.api_core.exceptions import ServiceUnavailable
  from google.api_core.exceptions import TooManyRequests
  from google.cloud.bigquery_storage_v1 import types as bq_storage_types
  from google.cloud.bigquery_storage_v1.services.big_query_write.async_client import BigQueryWriteAsyncClient
  import pyarrow as pa

  del location  # Storage Write API resolves location from the table itself.

  schema = _arrow_schema()
  arrow_rows = [_row_to_arrow_dict(r) for r in rows]
  try:
    record_batch = pa.RecordBatch.from_pylist(arrow_rows, schema=schema)
  except Exception as exc:
    log_to_file(config, f"DRAINER arrow_serialize_failed: {exc}")
    return False

  serialized_schema = schema.serialize().to_pybytes()
  serialized_batch = record_batch.serialize().to_pybytes()
  write_stream = (
      f"projects/{project}/datasets/{dataset}/tables/{table}/_default"
  )

  client = BigQueryWriteAsyncClient()
  try:
    req = bq_storage_types.AppendRowsRequest(
        write_stream=write_stream,
        # Writer attribution. Recorded server-side for Google support
        # diagnostics; not surfaced as a column in
        # INFORMATION_SCHEMA.WRITE_API_TIMELINE_BY_*. Adoption analytics
        # use the row-level attributes.writer block instead.
        trace_id=writer_label,
    )
    req.arrow_rows.writer_schema.serialized_schema = serialized_schema
    req.arrow_rows.rows.serialized_record_batch = serialized_batch

    attempt = 0
    delay = retry.initial_delay
    while True:
      try:

        async def _requests_iter():
          yield req

        async def _perform():
          responses = await client.append_rows(_requests_iter())
          async for response in responses:
            error = getattr(response, "error", None)
            error_code = getattr(error, "code", None)
            if error_code and error_code != 0:
              error_message = getattr(error, "message", "Unknown error")
              # gRPC: 4=DEADLINE_EXCEEDED, 13=INTERNAL, 14=UNAVAILABLE
              if error_code in (4, 13, 14):
                raise ServiceUnavailable(error_message)
              raise RuntimeError(
                  f"non_retryable_storage_error: {error_message}"
              )

        await asyncio.wait_for(_perform(), timeout=30.0)
        return True

      except (
          ServiceUnavailable,
          TooManyRequests,
          InternalServerError,
          asyncio.TimeoutError,
      ) as exc:
        attempt += 1
        if attempt > retry.max_retries:
          log_to_file(
              config,
              f"DRAINER batch_dropped_after_{retry.max_retries + 1}: {exc}",
          )
          return False
        sleep_for = min(delay * (1 + random.random()), retry.max_delay)
        log_to_file(
            config,
            f"DRAINER retry attempt={attempt} sleep={sleep_for:.2f} err={exc}",
        )
        await asyncio.sleep(sleep_for)
        delay *= retry.multiplier
      except Exception as exc:
        log_to_file(
            config,
            f"DRAINER unexpected_error: {exc}\n{traceback.format_exc()}",
        )
        return False
  finally:
    # Close the gRPC channel cleanly; ignore errors during shutdown.
    try:
      transport = getattr(client, "transport", None)
      close = getattr(transport, "close", None) if transport else None
      if close is not None:
        result = close()
        if asyncio.iscoroutine(result):
          await result
    except Exception:
      pass


# ---------------------------------------------------------------------------
# insert_rows_json fallback
# ---------------------------------------------------------------------------


def _ensure_table_exists(
    *,
    project: str,
    dataset: str,
    table: str,
    location: str | None,
    auto_create_table: bool,
    auto_create_dataset: bool,
) -> None:
  from google.cloud import bigquery
  from google.cloud.exceptions import NotFound

  client = bigquery.Client(project=project, location=location)
  dataset_id = f"{project}.{dataset}"
  if auto_create_dataset:
    try:
      client.get_dataset(dataset_id)
    except NotFound:
      ds = bigquery.Dataset(dataset_id)
      if location:
        ds.location = location
      client.create_dataset(ds)
  table_id = f"{project}.{dataset}.{table}"
  try:
    client.get_table(table_id)
    return
  except NotFound:
    if not auto_create_table:
      raise
  bq_table = bigquery.Table(table_id, schema=bq_schema(bigquery))
  bq_table.time_partitioning = bigquery.TimePartitioning(
      type_=bigquery.TimePartitioningType.DAY,
      field="timestamp",
  )
  bq_table.clustering_fields = ["event_type", "agent", "user_id"]
  bq_table.labels = {"adk_schema_version": "1"}
  client.create_table(bq_table)


def _write_batch_insert_rows_json(
    *,
    project: str,
    dataset: str,
    table: str,
    location: str | None,
    rows: list[dict[str, Any]],
    retry: _RetryConfig,
    config: BQAAConfig,
    auto_create_table: bool,
    auto_create_dataset: bool,
) -> bool:
  from google.api_core.exceptions import InternalServerError
  from google.api_core.exceptions import ServiceUnavailable
  from google.api_core.exceptions import TooManyRequests
  from google.cloud import bigquery

  try:
    _ensure_table_exists(
        project=project,
        dataset=dataset,
        table=table,
        location=location,
        auto_create_table=auto_create_table,
        auto_create_dataset=auto_create_dataset,
    )
  except Exception as exc:
    log_to_file(config, f"DRAINER ensure_table_failed: {exc}")
    return False

  client = bigquery.Client(project=project, location=location)
  table_id = f"{project}.{dataset}.{table}"
  attempt = 0
  delay = retry.initial_delay
  while True:
    try:
      errors = client.insert_rows_json(table_id, rows)
      if errors:
        log_to_file(config, f"DRAINER insert_rows_json errors: {errors}")
        return False
      return True
    except (
        ServiceUnavailable,
        TooManyRequests,
        InternalServerError,
    ) as exc:
      attempt += 1
      if attempt > retry.max_retries:
        log_to_file(
            config,
            f"DRAINER batch_dropped_after_{retry.max_retries + 1}: {exc}",
        )
        return False
      sleep_for = min(delay * (1 + random.random()), retry.max_delay)
      time.sleep(sleep_for)
      delay *= retry.multiplier
    except Exception as exc:
      log_to_file(
          config,
          f"DRAINER unexpected_error: {exc}\n{traceback.format_exc()}",
      )
      return False


# ---------------------------------------------------------------------------
# Drain loop
# ---------------------------------------------------------------------------


async def _drain_group_async(
    *,
    key: tuple,
    envelopes: list[_Envelope],
    retry: _RetryConfig,
    config: BQAAConfig,
    use_storage_api: bool,
    spool: PrivateDir,
) -> None:
  (
      project,
      dataset,
      table,
      location,
      writer_label,
      auto_create_table,
      auto_create_dataset,
  ) = key
  if not project or not dataset or not table:
    for env in envelopes:
      _quarantine(spool, env.path.name, reason="missing-config")
    return

  rows = [env.row for env in envelopes]
  success = False
  if use_storage_api:
    success = await _write_batch_storage_api(
        project=project,
        dataset=dataset,
        table=table,
        location=location,
        rows=rows,
        retry=retry,
        config=config,
        writer_label=writer_label or DEFAULT_WRITER_LABEL,
    )
    if not success:
      log_to_file(
          config,
          "DRAINER storage_api_failed, falling back to insert_rows_json",
      )

  if not success:
    # Fallback / second attempt path. Run in a thread so the event loop
    # isn't blocked by the synchronous BQ client. Use the per-envelope
    # auto-create policy that the producer recorded in the spool, not a
    # hard-coded default that would silently override their settings.
    success = await asyncio.to_thread(
        _write_batch_insert_rows_json,
        project=project,
        dataset=dataset,
        table=table,
        location=location,
        rows=rows,
        retry=retry,
        config=config,
        auto_create_table=auto_create_table,
        auto_create_dataset=auto_create_dataset,
    )

  if success:
    for env in envelopes:
      try:
        spool.unlink(env.path.name)
      except FileNotFoundError:
        pass
  else:
    for env in envelopes:
      _quarantine(spool, env.path.name, reason="write-failed")


async def _drain_once(config: BQAAConfig, use_storage_api: bool) -> int:
  # Re-checked every pass: the drainer outlives the check in ``_run``.
  # Everything below goes through the checked descriptor.
  with ensure_private_dir(config.spool_dir) as spool:
    envelopes: list[_Envelope] = []
    for name in _list_pending(spool):
      if len(envelopes) >= max(1, config.drain_batch_size):
        break
      quarantined: list[tuple[str, str]] = []
      try:
        env = _read_envelope(spool, name, quarantined=quarantined)
      except _SkippedEnvelope as skipped:
        if str(skipped) not in _reported_skips:
          _reported_skips.add(str(skipped))
          log_to_file(config, f"DRAINER skipped {skipped}")
        continue
      for quarantined_name, reason in quarantined:
        log_to_file(
            config,
            f"DRAINER quarantined {quarantined_name} ({reason}); "
            "moved to dead-letter/",
        )
      if env is not None:
        envelopes.append(env)
    if not envelopes:
      return 0
    grouped = _group_envelopes(envelopes)
    retry = _RetryConfig()
    await asyncio.gather(
        *(
            _drain_group_async(
                key=key,
                envelopes=batch,
                retry=retry,
                config=config,
                use_storage_api=use_storage_api,
                spool=spool,
            )
            for key, batch in grouped.items()
        )
    )
    return len(envelopes)


async def _run(config: BQAAConfig) -> None:
  pidfile = Path(config.spool_dir).expanduser() / ".drainer.pid"
  use_storage_api = _storage_write_available()
  with _try_acquire_pidfile(pidfile) as fd:
    if fd is None:
      return
    idle = 0.0
    while idle < config.drain_idle_seconds:
      wrote = await _drain_once(config, use_storage_api=use_storage_api)
      if wrote == 0:
        await asyncio.sleep(config.drain_poll_seconds)
        idle += config.drain_poll_seconds
      else:
        idle = 0.0


def _report_invalid_config(exc: Exception) -> int:
  """One-line diagnostic for BQAA_* settings ``from_env()`` rejects.

  Mirrors the hook entry: no traceback, and the message names the
  variable but not its value. The log file is resolved from
  ``BQAA_LOG_FILE`` / ``BQAA_STATE_DIR`` only, which are never parsed.
  """
  message = f"DRAINER invalid BQAA configuration: {exc}"
  print(f"bqaa-drainer: {message}", file=sys.stderr)
  log_to_file(
      BQAAConfig(
          project_id="",
          dataset="",
          log_file=os.environ.get("BQAA_LOG_FILE", DEFAULT_LOG_FILE),
          state_dir=os.environ.get("BQAA_STATE_DIR", DEFAULT_STATE_DIR),
      ),
      message,
  )
  return 1


def main(argv: list[str] | None = None) -> int:
  del argv
  try:
    config = BQAAConfig.from_env()
  except Exception as exc:  # E.g. BQAA_DRAIN_POLL_SECONDS=abc or 0.
    return _report_invalid_config(exc)
  if config.dry_run:
    return 0
  try:
    asyncio.run(_run(config))
  except Exception as exc:
    log_to_file(config, f"DRAINER fatal: {exc}\n{traceback.format_exc()}")
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
