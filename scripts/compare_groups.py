#!/usr/bin/env python3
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

"""Compare two groupings of the same sessions, pair by pair (#1011).

One file is the reference, for example a person's groups. The other holds the
groups to check, for example the SDK's issues. Two people can be compared the
same way. Over all pairs of sessions the script prints:

* precision: of the pairs the second file puts together, the share the
  reference also puts together
* recall: of the pairs the reference puts together, the share the second file
  also puts together
* the three pair counts behind them, and how many sessions are in a group

Both files are CSV with a header and the columns ``identity_key`` and
``group``. A blank group means the session is waiting: it forms no pairs and is
not in a group. Other columns are ignored. If other cells of the row are
filled, keep the comma before the blank group, which some spreadsheets drop:

  identity_key,session_id,group
  k1,s1,

A row with only the key needs no comma. See ``scripts/README.md``.

Standard library only: no BigQuery and no model. Bad input exits with 2.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
import csv
import dataclasses
import sys

KEY_COLUMN = "identity_key"
GROUP_COLUMN = "group"
_NAMED_IN_ERRORS = 3


class InputError(Exception):
  """A file that can't be compared. The message is for the user."""


@dataclasses.dataclass(frozen=True)
class Comparison:
  """Counts of sessions and of pairs of sessions."""

  sessions: int
  reference_grouped: int
  other_grouped: int
  reference_pairs: int
  other_pairs: int
  shared_pairs: int


def _some(names: Iterable[str]) -> str:
  names = sorted(names)
  more = len(names) - _NAMED_IN_ERRORS
  return ", ".join(names[:_NAMED_IN_ERRORS]) + (
      f" and {more} more" if more > 0 else ""
  )


def _column(header: list[str], name: str, path: str) -> int:
  if header.count(name) != 1:
    problem = "more than one" if name in header else "no"
    raise InputError(
        f"{path}: {problem} column {name!r} in the header"
        f" (found: {', '.join(header)})"
    )
  return header.index(name)


def read_groups(path: str) -> dict[str, str]:
  """Returns the group of each session key, "" for a waiting session.

  Spaces around names, rows without any text and a byte order mark, which
  Excel writes, are dropped.

  Raises:
    InputError: the file can't be read, or a row is unclear.
  """
  groups: dict[str, str] = {}
  repeated = set()
  try:
    with open(path, encoding="utf-8-sig", newline="") as file:
      reader = csv.reader(file, strict=True)
      stripped = ([cell.strip() for cell in row] for row in reader)
      rows = (row for row in stripped if any(row))
      header = next(rows, None)
      if header is None:
        raise InputError(f"{path}: the file is empty")
      key_index = _column(header, KEY_COLUMN, path)
      group_index = _column(header, GROUP_COLUMN, path)
      for row in rows:
        where = f"{path}, line {reader.line_num}"
        if len(row) > len(header):
          raise InputError(
              f"{where}: {len(row)} columns, but the header has {len(header)}."
              " A name with a comma needs quotes."
          )
        # A row may leave out its last cells: they are blank. If that includes
        # the group although other cells are filled, one may be missing before.
        if len(row) <= group_index and any(
            cell for i, cell in enumerate(row) if i != key_index
        ):
          raise InputError(
              f"{where}: {len(row)} columns, but the header has {len(header)}."
              " If the session is waiting, a trailing comma may be missing:"
              " a blank group still needs the comma before it."
          )
        row += [""] * (len(header) - len(row))
        key = row[key_index]
        if not key:
          raise InputError(f"{where}: blank {KEY_COLUMN}")
        if key in groups:
          repeated.add(key)
        groups[key] = row[group_index]
  except OSError as error:
    raise InputError(f"{path}: {error.strerror}") from error
  except UnicodeDecodeError as error:
    raise InputError(f"{path}: not a UTF-8 text file") from error
  except csv.Error as error:
    raise InputError(f"{path}: not a valid CSV file ({error})") from error
  if repeated:
    raise InputError(
        f"{path}: sessions listed more than once: {len(repeated)}"
        f" ({_some(repeated)})"
    )
  if not groups:
    raise InputError(f"{path}: no sessions below the header")
  return groups


def _pairs(sizes: Iterable[int]) -> int:
  return sum(size * (size - 1) // 2 for size in sizes)


def compare(reference: dict[str, str], other: dict[str, str]) -> Comparison:
  """Counts pairs from group sizes, so no pair is ever listed.

  Both arguments map the same session keys to groups, "" for none.

  Raises:
    ValueError: the arguments have different session keys.
  """
  if reference.keys() != other.keys():
    raise ValueError("reference and other must have the same session keys")
  reference_sizes = Counter(group for group in reference.values() if group)
  other_sizes = Counter(group for group in other.values() if group)
  shared_sizes = Counter(
      (group, other[key])
      for key, group in reference.items()
      if group and other[key]
  )
  return Comparison(
      sessions=len(reference),
      reference_grouped=sum(reference_sizes.values()),
      other_grouped=sum(other_sizes.values()),
      reference_pairs=_pairs(reference_sizes.values()),
      other_pairs=_pairs(other_sizes.values()),
      shared_pairs=_pairs(shared_sizes.values()),
  )


def _check_same_sessions(
    reference: dict[str, str], other: dict[str, str], paths: tuple[str, str]
) -> None:
  problems = [
      f"only in {path}: {len(keys)} ({_some(keys)})"
      for path, keys in zip(
          paths,
          (reference.keys() - other.keys(), other.keys() - reference.keys()),
      )
      if keys
  ]
  if problems:
    raise InputError(
        "the files cover different sessions; " + "; ".join(problems)
    )


def _percent(part: int, whole: int) -> str:
  """A share that reads 0.0% or 100.0% only when it is exactly that."""
  text = f"{part / whole:.1%}"
  if text == "100.0%" and part < whole:
    return ">99.9%"
  if text == "0.0%" and part > 0:
    return "<0.1%"
  return text


def _score(name: str, shared: int, pairs: int, path: str) -> str:
  if not pairs:
    return f"{name}: undefined ({path} has no pairs)"
  return (
      f"{name}: {_percent(shared, pairs)} ({shared} of {pairs} pairs in {path})"
  )


def render(result: Comparison, reference_path: str, other_path: str) -> str:
  """The report as text."""
  lines = [f"Sessions: {result.sessions}"]
  for path, grouped, pairs in (
      (reference_path, result.reference_grouped, result.reference_pairs),
      (other_path, result.other_grouped, result.other_pairs),
  ):
    share = _percent(grouped, result.sessions) if result.sessions else "none"
    lines.append(f"{path}: {grouped} in a group ({share}), pairs: {pairs}")
  lines += [
      f"Pairs in both: {result.shared_pairs}",
      _score("Precision", result.shared_pairs, result.other_pairs, other_path),
      _score(
          "Recall", result.shared_pairs, result.reference_pairs, reference_path
      ),
  ]
  return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(
      description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  parser.add_argument("reference", help="CSV with a person's groups")
  parser.add_argument("other", help="CSV with the groups to check")
  args = parser.parse_args(argv)
  try:
    reference = read_groups(args.reference)
    other = read_groups(args.other)
    _check_same_sessions(reference, other, (args.reference, args.other))
  except InputError as error:
    print(f"ERROR: {error}", file=sys.stderr)
    return 2
  print(render(compare(reference, other), args.reference, args.other))
  return 0


if __name__ == "__main__":
  sys.exit(main())
