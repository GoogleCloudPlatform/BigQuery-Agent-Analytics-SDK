# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for scripts/compare_groups.py. Expected counts are worked out by hand."""

import ast
import dataclasses
from datetime import timedelta
import importlib.util
from itertools import combinations
from pathlib import Path
import random
import re
import subprocess
import sys

import pytest

from bigquery_agent_analytics.categorical_evaluator import _categorical_identity_key
from bigquery_agent_analytics.failure_diagnosis import combine_diagnosis
from bigquery_agent_analytics.issue_store import create_issue
from bigquery_agent_analytics.issue_store import record_diagnoses
from bigquery_agent_analytics.trace import TraceIdentity
from bigquery_agent_analytics.trace import TraceScope

from .test_issue_store import _judge
from .test_issue_store import _session
from .test_issue_store import bq  # noqa: F401
from .test_issue_store import client  # noqa: F401
from .test_issue_store import DAY_1

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "compare_groups.py"
README = (ROOT / "scripts" / "README.md").read_text(encoding="utf-8")


def _load_script():
  spec = importlib.util.spec_from_file_location("compare_groups", SCRIPT)
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  # dataclasses resolve string annotations through sys.modules.
  sys.modules[spec.name] = module
  spec.loader.exec_module(module)
  return module


cg = _load_script()

PERSON = "1,a\n2,a\n3,a\n4,b\n5,b\n"
SDK = "1,x\n2,x\n3,y\n4,y\n5,\n"


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
  """Runs main() on two files, given as rows or as a whole file in bytes."""
  monkeypatch.chdir(tmp_path)

  def _run(person, sdk):
    for name, content in (("person.csv", person), ("sdk.csv", sdk)):
      if isinstance(content, str):
        content = f"identity_key,group\n{content}".encode()
      Path(name).write_bytes(content)
    code = cg.main(["person.csv", "sdk.csv"])
    captured = capsys.readouterr()
    assert (code, captured.err) == (0, "") or (code, captured.out) == (2, "")
    return code, captured.out or captured.err

  return _run


@pytest.fixture
def scores(run):
  """The precision and recall that are printed for two files."""

  def _scores(person, sdk):
    code, out = run(person, sdk)
    assert code == 0, out
    return tuple(
        re.search(rf"^{name}: (\S+) \(", out, re.M).group(1)
        for name in ("Precision", "Recall")
    )

  return _scores


class TestAcceptanceCriteria:
  """The issue's criteria, in its order."""

  def test_group_names_do_not_matter(self, scores):
    renamed = "1,b\n2,b\n3,b\n4,a\n5,a\n"
    assert scores(PERSON, renamed) == ("100.0%", "100.0%")

  @pytest.mark.parametrize("person_c", ["", "alone"])
  def test_a_session_alone_may_wait(self, scores, person_c):
    person = f"A,x\nB,x\nC,{person_c}\n"
    assert scores(person, "A,i\nB,i\nC,\n") == ("100.0%", "100.0%")

  def test_everything_waiting(self, run):
    code, out = run(PERSON, "1,\n2,\n3,\n4,\n5,\n")
    assert code == 0
    assert "sdk.csv: 0 in a group (0.0%), pairs: 0\n" in out
    assert "Precision: undefined (sdk.csv has no pairs)\n" in out
    assert "Recall: 0.0% (0 of 4 pairs in person.csv)\n" in out

  def test_no_pairs_is_undefined(self, scores):
    apart = "1,a\n2,b\n3,c\n4,d\n5,\n"
    assert scores(apart, SDK) == ("0.0%", "undefined")
    assert scores(apart, apart) == ("undefined", "undefined")

  def test_repeated_or_different_sessions_are_rejected(self, run):
    code, err = run(PERSON + "2,b\n2,b\n5,b\n", SDK)
    assert code == 2
    assert err == (
        "ERROR: person.csv: sessions listed more than once: 2 (2, 5)\n"
    )
    code, err = run(PERSON + "6,\n7,\n8,\n9,\n", SDK + "0,\n")
    assert code == 2
    assert err == (
        "ERROR: the files cover different sessions; only in person.csv: 4"
        " (6, 7, 8 and 1 more); only in sdk.csv: 1 (0)\n"
    )

  def test_sessions_are_matched_by_scoped_key(self, run, scores):
    """One session ID, used by two users and in two runs of one of them."""
    runs = [
        ("alice", TraceScope("exp-1")),
        ("alice", TraceScope("exp-2")),
        ("bob", TraceScope("exp-1")),
    ]
    keys = [
        _categorical_identity_key(TraceIdentity("s1", user, "support"), scope)
        for user, scope in runs
    ]
    header = "session_id,identity_key,group\n"
    person, sdk = (
        (header + "".join(f"s1,{k},{g}\n" for k, g in zip(keys, groups)))
        for groups in ("aab", "xyy")
    )
    assert scores(person.encode(), sdk.encode()) == ("0.0%", "0.0%")
    code, err = run(b"session_id,group\ns1,a\n", sdk.encode())
    assert code == 2
    assert err == (
        "ERROR: person.csv: no column 'identity_key' in the header"
        " (found: session_id, group)\n"
    )

  def test_needs_only_the_standard_library(self, tmp_path):
    imported = {
        name.split(".")[0]
        for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8")))
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in (
            [node.module]
            if isinstance(node, ast.ImportFrom)
            else [alias.name for alias in node.names]
        )
    }
    assert imported <= sys.stdlib_module_names
    # -I and -S leave out the installed packages, this SDK included.
    for name, rows in (("person.csv", PERSON), ("sdk.csv", SDK)):
      (tmp_path / name).write_text(f"identity_key,group\n{rows}")
    done = subprocess.run(
        [sys.executable, "-I", "-S", SCRIPT, "person.csv", "sdk.csv"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stderr) == (0, "")
    # The guide shows exactly this output.
    command = "$ python scripts/compare_groups.py person.csv sdk.csv\n"
    assert f"```bash\n{command}{done.stdout}```" in README

  def test_can_be_imported_without_side_effects(self):
    code = (
        "import sys; before = list(sys.path); import scripts.compare_groups;"
        " assert sys.path == before"
    )
    done = subprocess.run(
        [sys.executable, "-S", "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


class TestScores:

  def test_example_counts(self):
    person = dict(zip("12345", "aaabb"))
    sdk = dict(zip("12345", ["x", "x", "y", "y", ""]))
    assert cg.compare(person, sdk) == cg.Comparison(
        sessions=5,
        reference_grouped=5,
        other_grouped=4,
        reference_pairs=4,
        other_pairs=2,
        shared_pairs=1,
    )

  def test_swapping_the_files_swaps_the_scores(self, scores):
    assert scores(PERSON, SDK) == ("50.0%", "25.0%")
    assert scores(SDK, PERSON) == ("25.0%", "50.0%")

  def test_everything_in_one_group(self, scores):
    # 5 sessions are 10 pairs, and the person has 4 of them.
    together = "1,x\n2,x\n3,x\n4,x\n5,x\n"
    assert scores(PERSON, together) == ("40.0%", "100.0%")

  def test_everything_apart_is_grouped_without_pairs(self, run):
    code, out = run(PERSON, "1,a\n2,b\n3,c\n4,d\n5,e\n")
    assert code == 0
    assert "sdk.csv: 5 in a group (100.0%), pairs: 0\n" in out
    assert "Precision: undefined" in out
    assert "Recall: 0.0%" in out

  def test_counts_match_listing_every_pair(self):
    rng = random.Random(1011)
    for _ in range(300):
      keys = [str(i) for i in range(rng.randint(1, 14))]
      names = [""] + list("abcde")[: rng.randint(1, 5)]
      one, two = ({k: rng.choice(names) for k in keys} for _ in range(2))
      pairs_one, pairs_two = (
          {(a, b) for a, b in combinations(keys, 2) if g[a] and g[a] == g[b]}
          for g in (one, two)
      )
      result = cg.compare(one, two)
      assert result.reference_pairs == len(pairs_one)
      assert result.other_pairs == len(pairs_two)
      assert result.shared_pairs == len(pairs_one & pairs_two)
      assert result.reference_grouped == sum(1 for g in one.values() if g)
      assert result.other_grouped == sum(1 for g in two.values() if g)

  def test_large_files_are_counted_without_listing_pairs(self):
    # One group of 100,000 has 4,999,950,000 pairs. Two halves of 50,000
    # have 1,249,975,000 each.
    keys = [str(i) for i in range(100_000)]
    result = cg.compare(
        dict.fromkeys(keys, "all"), {k: str(int(k) % 2) for k in keys}
    )
    assert result.reference_pairs == 4_999_950_000
    assert result.other_pairs == result.shared_pairs == 2_499_950_000

  def test_different_sessions_are_refused_from_python(self):
    for one, two in (({"1": "a"}, {}), ({"1": "a"}, {"2": "a"})):
      with pytest.raises(ValueError, match="same session keys"):
        cg.compare(one, two)

  def test_no_sessions_from_python(self):
    text = cg.render(cg.compare({}, {}), "one", "two")
    assert "one: 0 in a group (none), pairs: 0\n" in text
    assert "Precision: undefined (two has no pairs)\n" in text

  @pytest.mark.parametrize(
      "grouped, share",
      [
          (0, "0.0%"),
          (1, "<0.1%"),
          (5, "0.1%"),
          (9_994, "99.9%"),
          (9_999, ">99.9%"),
          (10_000, "100.0%"),
      ],
  )
  def test_only_all_and_none_read_100_and_0_percent(self, grouped, share):
    groups = {str(i): "a" if i < grouped else "" for i in range(10_000)}
    text = cg.render(cg.compare(groups, groups), "one", "two")
    assert f"one: {grouped} in a group ({share}), pairs: " in text

  def test_a_score_just_below_all_is_not_100_percent(self):
    result = cg.Comparison(10, 10, 10, 10_000, 10_000, 9_999)
    text = cg.render(result, "one", "two")
    assert "Precision: >99.9% (9999 of 10000 pairs in two)" in text


class TestInput:

  @pytest.mark.parametrize(
      "content, message",
      [
          (b"", "person.csv: the file is empty"),
          (b"\n\n", "person.csv: the file is empty"),
          (b"identity_key,group\n", "person.csv: no sessions below the header"),
          (
              b"identity_key,issue\n1,a\n",
              "person.csv: no column 'group' in the header"
              " (found: identity_key, issue)",
          ),
          (
              b"identity_key,group,group\n1,a,b\n",
              "person.csv: more than one column 'group' in the header"
              " (found: identity_key, group, group)",
          ),
          (b"identity_key,group\n1,a\n  ,a\n", "line 3: blank identity_key"),
          (b"group,identity_key\na,1\na\n", "line 3: blank identity_key"),
          (b"identity_key,group\n1,a,b\n", "line 2: 3 columns, but the"),
          (b"identity_key,note,group\n1,a\n", "line 2: 2 columns, but the"),
          (b"note,identity_key,group\na,1\n", "line 2: 2 columns, but the"),
          (b",\n,,\n", "person.csv: the file is empty"),
          (b'identity_key,group\n1,"a\n2,b\n', "not a valid CSV file"),
          ("identity_key,group\n1,é\n".encode("latin-1"), "not a UTF-8 text"),
          ("identity_key,group\n1,a\n".encode("utf-16"), "not a UTF-8 text"),
      ],
  )
  def test_bad_files_are_rejected(self, run, content, message):
    code, err = run(content, SDK)
    assert code == 2
    assert err.startswith("ERROR: person.csv") and message in err

  def test_a_dropped_trailing_comma_is_named(self, run, capsys):
    header = "identity_key,session_id,group\n"
    code, err = run(f"{header}k1,s1\n".encode(), "k1,a\n")
    assert (code, err) == (
        2,
        "ERROR: person.csv, line 2: 2 columns, but the header has 3. If the"
        " session is waiting, a trailing comma may be missing: a blank group"
        " still needs the comma before it.\n",
    )
    for row in ("k1,s1,", "k1"):
      code, out = run(f"{header}{row}\n".encode(), "k1,a\n")
      assert code == 0 and "person.csv: 0 in a group (0.0%)" in out
    with pytest.raises(SystemExit):
      cg.main(["--help"])
    assert "\n  k1,s1,\n" in capsys.readouterr().out

  def test_missing_file_and_exit_code(self, tmp_path):
    done = subprocess.run(
        [sys.executable, SCRIPT, "none.csv", "none.csv"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == "ERROR: none.csv: No such file or directory\n"

  def test_a_spreadsheet_file_is_read(self, scores):
    """Byte order mark, CRLF, spaces, empty lines and extra columns."""
    person = (
        "\ufeffidentity_key , note, group\r\n"
        ' 1,"slow, twice",a \r\n2,,a\r\n\r\n3,,a\r\n4,, b\r\n5,,b\r\n'
    )
    assert scores(person.encode(), PERSON) == ("100.0%", "100.0%")

  def test_rows_without_text_are_skipped(self, run, scores):
    """Some spreadsheets write only commas for a cleared line."""
    assert scores(PERSON + ",\n , \n", ",\n" + PERSON) == ("100.0%", "100.0%")
    code, err = run(PERSON + ",\n,b\n", PERSON)
    assert code == 2 and "line 8: blank identity_key" in err

  def test_cells_after_the_group_may_be_left_out(self, scores):
    person = b"identity_key,group,note\n1,a\n2,a,slow\n3\n"
    assert scores(person, "1,a\n2,a\n3,\n") == ("100.0%", "100.0%")

  @pytest.mark.parametrize("person", ["1,\n2,\n", "1,  \n2, \n", "1\n2\n"])
  def test_a_blank_or_omitted_group_is_waiting(self, run, person):
    code, out = run(person, "1,a\n2,a\n")
    assert code == 0
    assert "person.csv: 0 in a group (0.0%), pairs: 0\n" in out
    assert "Recall: undefined (person.csv has no pairs)\n" in out

  def test_the_word_null_is_a_name(self, scores):
    assert scores("1,null\n2,null\n", "1,a\n2,a\n") == ("100.0%", "100.0%")

  def test_names_differ_by_case(self, scores):
    assert scores("1,a\n2,A\n", "1,a\n2,a\n") == ("0.0%", "undefined")


def _on_no_tool(session_id):
  """A failure on a row that is not a tool call: its issue has a NULL tool."""
  base = _session(session_id, diagnosed_at=DAY_1)
  span = base.session_events[-1]["span_id"]
  engine = dataclasses.replace(base.diagnosis.engine, span_id=span)
  label = dataclasses.replace(base.diagnosis.judge.label, span_id=span)
  judge = dataclasses.replace(base.diagnosis.judge, label=label)
  return dataclasses.replace(base, diagnosis=combine_diagnosis([engine], judge))


def test_documented_query_exports_the_issues(bq, client, scores):  # noqa: F811
  """The guide's query, run on tables the issue store wrote."""
  sql = re.search(r"```sql\n(WITH ranked AS .*?)```", README, re.S).group(1)
  sql = sql.replace("my-project.agent_analytics", "test-project.analytics")
  no_answer = _judge(primary_category="unknown")
  recorded = record_diagnoses(
      client,
      [
          _session("s1", diagnosed_at=DAY_1),
          _session("s2", diagnosed_at=DAY_1),
          # The same session ID as another user, on another tool.
          _session("s2", user="bob", tool="search", diagnosed_at=DAY_1),
          _session("s3", tool="no_issue_yet", diagnosed_at=DAY_1),
          _session("s4", judge=no_answer, diagnosed_at=DAY_1),
          _on_no_tool("s5"),
          _session("s6", diagnosed_at=DAY_1),
          _session(
              "s7", failed_at=DAY_1 + timedelta(hours=2), diagnosed_at=DAY_1
          ),
      ],
  )
  assert recorded[4].match_status == "waiting"
  assert recorded[5].fields.tool is None
  fetch = create_issue(client, recorded[0].fields)
  search = create_issue(client, recorded[2].fields)
  no_tool = create_issue(client, recorded[5].fields)
  # Two writers can store the same issue twice.
  bq.db.execute(
      "INSERT INTO `test-project.analytics.agent_issues`"
      " SELECT * FROM `test-project.analytics.agent_issues`"
  )
  # s6 went on for hours after the failure, and s7 was stored before the column.
  evidence = "`test-project.analytics.agent_issue_evidence`"
  bq.db.execute(
      f"UPDATE {evidence} SET session_time ="
      f" (SELECT MAX(session_time) FROM {evidence}) WHERE session_id = 's6'"
  )
  bq.db.execute(
      f"UPDATE {evidence} SET session_time = NULL WHERE session_id = 's7'"
  )
  # s1 again, as waiting: the newest diagnosis counts. For s5 to s7 the newest
  # one saw less of the session, as when the shorter of two batches ends last.
  later = DAY_1.replace(day=2)
  record_diagnoses(
      client,
      [
          _session("s1", judge=no_answer, diagnosed_at=later),
          _session(
              "s5", failed_at=DAY_1 - timedelta(hours=1), diagnosed_at=later
          ),
          *(
              _session(
                  session_id,
                  judge=no_answer,
                  failed_at=DAY_1 + timedelta(hours=1),
                  diagnosed_at=later,
              )
              for session_id in ("s6", "s7")
          ),
      ],
  )

  rows = [dict(row) for row in bq.db.execute(sql)]
  keys = [r.identity_key for r in recorded]
  assert {r["identity_key"]: r["group"] for r in rows} == dict(
      zip(keys, ["", fetch, search, "", "", no_tool, fetch, fetch])
  )
  assert [r["identity_key"] for r in rows] == sorted(keys)
  assert list(rows[0]) == ["identity_key", "session_id", "group"]
  counts = {
      r["issue_id"]: r["session_count"] for r in bq.rows("agent_issues_summary")
  }
  assert counts == {fetch: 3, search: 1, no_tool: 1}

  exported = "identity_key,session_id,group\n" + "".join(
      ",".join(row.values()) + "\n" for row in rows
  )
  assert scores(exported.encode(), exported.encode()) == ("100.0%", "100.0%")
