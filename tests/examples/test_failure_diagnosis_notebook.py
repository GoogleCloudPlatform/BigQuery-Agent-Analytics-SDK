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

"""Runs examples/failure_diagnosis_demo.ipynb offline and checks its results.

CI does not execute notebooks, so this test does: it joins the code cells
(dropping the ``!pip install`` line of the SDK; any other shell or magic
line fails the test), executes them with sockets disabled, and checks
the outcomes the notebook prints. The notebook uses synthetic sessions and
a scripted judge, so nothing here touches BigQuery or a model.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import socket
from types import SimpleNamespace

from google.cloud import bigquery
import pytest

_NOTEBOOK = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "failure_diagnosis_demo.ipynb"
)


def _cells(kind, notebook=None):
  nb = json.loads((notebook or _NOTEBOOK).read_text(encoding="utf-8"))
  return [c for c in nb["cells"] if c["cell_type"] == kind]


def _is_install_line(line):
  line = line.strip()
  return line.startswith("!pip install") and "bigquery-agent-analytics" in line


def _code(notebook=None):
  lines = []
  for cell in _cells("code", notebook):
    for line in "".join(cell["source"]).splitlines():
      if _is_install_line(line):
        continue
      if line.lstrip().startswith(("!", "%")):
        raise AssertionError(
            f"shell or magic line outside the install cell: {line.strip()!r};"
            " this test cannot run it"
        )
      lines.append(line)
    lines.append("")
  return "\n".join(lines)


@pytest.fixture(scope="module")
def ns():
  namespace = {"__name__": "__notebook__"}
  out = io.StringIO()

  def no_network(*args, **kwargs):
    raise OSError("network disabled in this test")

  with pytest.MonkeyPatch.context() as mp:
    mp.setattr(socket.socket, "connect", no_network)
    mp.setattr(socket.socket, "connect_ex", no_network)
    mp.setattr(socket, "getaddrinfo", no_network)
    mp.setattr(socket, "create_connection", no_network)
    with contextlib.redirect_stdout(out):
      # dont_inherit: compile without this module's __future__ flags, so
      # annotations are evaluated eagerly, as in Colab.
      code = compile(_code(), str(_NOTEBOOK), "exec", dont_inherit=True)
      exec(code, namespace)
  namespace["__stdout__"] = out.getvalue()
  return namespace


def test_notebook_shape():
  nb = json.loads(_NOTEBOOK.read_text(encoding="utf-8"))
  assert nb["nbformat"] == 4
  code = _cells("code")
  assert "Licensed under the Apache License" in "".join(code[0]["source"])
  for cell in code:
    assert cell["outputs"] == [] and cell["execution_count"] is None
  text = _NOTEBOOK.read_text(encoding="utf-8")
  assert "USE_LIVE_JUDGE = False" in text
  for link in ("colab.research.google.com/github/", "github.com/"):
    for line in text.splitlines():
      if link in line and "href" in line:
        assert "GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK" in line


def _write_notebook(path, sources):
  cells = [
      {
          "cell_type": "code",
          "execution_count": None,
          "metadata": {},
          "outputs": [],
          "source": source.splitlines(keepends=True),
      }
      for source in sources
  ]
  path.write_text(json.dumps({"cells": cells}), encoding="utf-8")
  return path


_INSTALL = (
    '!pip install -q "bigquery-agent-analytics @ '
    'git+https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK.git@main"'
)


def test_code_drops_only_the_install_line(tmp_path):
  notebook = _write_notebook(tmp_path / "nb.ipynb", [_INSTALL, "x = 1"])
  assert _code(notebook) == "\nx = 1\n"


@pytest.mark.parametrize(
    "source",
    [
        "%env DATA=/tmp/x\nx = 1",
        "!gcloud config set project p",
        "%%capture\nprint('hidden')",
        "!pip install -q other-package",
        "  !ls /data",
    ],
)
def test_code_rejects_other_shell_and_magic_lines(tmp_path, source):
  notebook = _write_notebook(tmp_path / "nb.ipynb", [_INSTALL, source])
  with pytest.raises(AssertionError, match="outside the install cell"):
    _code(notebook)


def test_synthetic_data_only(ns):
  assert all(sid.startswith("syn-") for sid in ns["CASES"])
  files = set(ns["FILES"].split("\n"))
  for rows in ns["CASES"].values():
    for row in rows:
      for path in re.findall(r"/data/([\w.]+)", row["content"] or ""):
        assert path in files or path == "rain_2024.csv", path


def test_outcome_counts(ns):
  assert ns["outcomes_without_checks"] == {
      "excluded": 1,
      "agreed": 4,
      "disagreed": 2,
      "engine_only": 0,
      "judge_only": 4,
      "none": 1,
  }
  assert ns["outcomes_with_checks"] == {
      "excluded": 1,
      "agreed": 6,
      "disagreed": 2,
      "engine_only": 0,
      "judge_only": 2,
      "none": 1,
  }


def test_primary_rule_per_session(ns):
  primary = ns["primary_label"]
  expected = {
      "syn-abort": "TB-ABORT",
      "syn-in-answer": "FIN-IN-ANSWER",
      "syn-call-cap": "TW-CALL-CAP",
      "syn-preview-only": "IE-PREVIEW-ONLY",
      "syn-wrong-year": "CHK-REFERENCE-SOURCE",
      "syn-units": "CHK-SIGN-SCALE",
      "syn-median": None,
      "syn-planning": None,
      "syn-cap-after-wrong-file": "TW-CALL-CAP",
      "syn-no-answer": "FIN-NO-ANSWER",
      "syn-reference-doubt": None,
      "syn-unclear": None,
  }
  got = {}
  for sid, labels in ns["RULE_LABELS_WITH_CHECKS"].items():
    label = primary(labels)
    got[sid] = label.rule_id if label else None
  assert got == expected
  without = {
      sid: (primary(labels).rule_id if primary(labels) else None)
      for sid, labels in ns["RULE_LABELS"].items()
  }
  assert without["syn-wrong-year"] is None and without["syn-units"] is None
  capped = {d.session_id: d for d in ns["diagnoses_with_checks"]}[
      "syn-cap-after-wrong-file"
  ]
  assert capped.engine_secondary == ("wrong source",)


def test_judge_statuses(ns):
  statuses = {d.session_id: d.judge.status for d in ns["diagnoses_with_checks"]}
  assert statuses.pop("syn-reference-doubt") == "excluded"
  assert statuses.pop("syn-unclear") == "unknown"
  assert set(statuses.values()) == {"labeled"}


def test_scripted_replies_validate(ns):
  for sid in ns["CASES"]:
    dossier = ns["build_dossier"](
        sid,
        ns["CASES"][sid],
        profile=ns["PROFILE"],
        tasks=ns["TASKS"],
        references=ns["REFERENCES"],
        context=ns["CONTEXT"],
    )
    fields, why = ns["validate_judge_reply"](
        ns["REPLIES"][sid], dossier, exclusions=ns["EXCLUSIONS"]
    )
    assert why is None, (sid, why)


def test_accepted_labels_match_intent(ns):
  accepted = {
      d.session_id: d.failure_category
      for d in ns["diagnoses_with_checks"]
      if d.accepted
  }
  assert accepted == {
      "syn-abort": "tool blockers",
      "syn-in-answer": "finalization",
      "syn-call-cap": "turn-waste",
      "syn-preview-only": "incomplete evidence",
      "syn-wrong-year": "wrong source",
      "syn-units": "execution/computation",
  }


def test_judge_runs_once(ns):
  assert ns["judge_batches"] == 1


def test_single_session_example(ns):
  one = ns["one"]
  assert (
      one.outcome,
      one.accepted,
      one.failure_category,
      one.engine.rule_id,
      one.judge.status,
      one.anchors_agree,
  ) == ("agreed", True, "tool blockers", "TB-ABORT", "labeled", False)


def test_paraphrased_quote_rejected(ns):
  _, why = ns["validate_judge_reply"](
      ns["paraphrased"], ns["dossier"], exclusions=ns["EXCLUSIONS"]
  )
  assert why is not None and why.startswith("evidence_quote must be")
  assert "rejected: evidence_quote must be" in ns["__stdout__"]


def test_live_pipeline_without_references_or_checks(ns):
  # Section 7's pipeline with the LIVE_* defaults and a scripted judge,
  # plus a check that must stay silent without a reference answer.
  sessions = {sid: ns["CASES"][sid] for sid in ("syn-units", "syn-wrong-year")}
  diagnoses = ns["diagnose_sessions"](
      sessions,
      ns["ScriptedJudge"](ns["REPLIES"]),
      profile=ns["LIVE_PROFILE"],
      tasks=ns["LIVE_TASKS"],
      references=ns["LIVE_REFERENCES"],
      context=ns["LIVE_CONTEXT"],
      checks=[ns["sign_or_scale_check"]] + list(ns["LIVE_CHECKS"]),
      exclusions=ns["LIVE_EXCLUSIONS"],
  )
  assert [d.outcome for d in diagnoses] == ["judge_only", "judge_only"]


def test_raising_check_stops_before_the_judge(ns):
  def boom(facts):
    raise RuntimeError("bad check")

  judge = ns["ScriptedJudge"](ns["REPLIES"])
  with pytest.raises(RuntimeError, match="bad check"):
    ns["diagnose_sessions"](
        {"syn-units": ns["CASES"]["syn-units"]},
        judge,
        profile=ns["PROFILE"],
        tasks=ns["TASKS"],
        references=ns["REFERENCES"],
        context=ns["CONTEXT"],
        checks=[boom],
        exclusions=ns["EXCLUSIONS"],
    )
  assert judge.calls == 0


def test_sign_scale_check_tiny_reference(ns):
  facts = ns["collect_session_facts"](
      ns["CASES"]["syn-units"],
      profile=ns["PROFILE"],
      reference_answer="1e-320",
  )
  assert ns["sign_or_scale_check"](facts) is None


@pytest.mark.parametrize(
    "reference", [None, "ST2", "4.5 mm", "[4.5, 3.0]", [4.5], True]
)
def test_sign_scale_check_ignores_non_numbers(ns, reference):
  facts = ns["collect_session_facts"](
      ns["CASES"]["syn-units"],
      profile=ns["PROFILE"],
      reference_answer=reference,
  )
  assert ns["sign_or_scale_check"](facts) is None


@pytest.mark.parametrize("reference", ["4.5", 4.5])
def test_sign_scale_check_on_numbers(ns, reference):
  facts = ns["collect_session_facts"](
      ns["CASES"]["syn-units"],
      profile=ns["PROFILE"],
      reference_answer=reference,
  )
  label = ns["sign_or_scale_check"](facts)
  assert label is not None and label.rule_id == "CHK-SIGN-SCALE"


@pytest.mark.parametrize(
    "code, expected",
    [
        ("df = pd.read_csv('/data/x.csv')", ["x.csv"]),
        ("df = pd.read_csv('/d/A.CSV')", ["a.csv"]),
        ("df = pd.read_csv('/d/a.csv.gz')", ["a.csv.gz"]),
        ("df = pd.read_csv(p)  # was 'b.csv'", []),
        ("df.to_csv('/tmp/out.csv')", []),
        ("df = pd.read_csv(f'/d/{y}.csv')", []),
        ("this is not python ((", []),
        # #691: open() is a write only when its mode writes.
        ("df = open('weather.csv').read()", ["weather.csv"]),
        ("f = open('archive.csv')", ["archive.csv"]),
        ("f = open('rain.csv', encoding='ascii')", ["rain.csv"]),
        ("f = open('rain.csv', 'r', encoding='ascii')", ["rain.csv"]),
        ("f = open(os.path.join('data', 'archive.csv'))", ["archive.csv"]),
        ("f = open('rain.csv', mode='rb')", ["rain.csv"]),
        ("f = open('w.csv', 'w')", []),
        ("f = open('a.csv', mode='a')", []),
        ("f = open('x.csv', 'x')", []),
        ("f = open('r.csv', 'r+')", []),
        ("f = io.open('out.csv', 'wb')", []),
        ("f = Path('out.csv').open('w')", []),
        ("f = Path('in.csv').open()", ["in.csv"]),
        ("df.to_csv(\n    '/tmp/out.csv',\n)", []),
        # A path-first open() on an object or another module: the path is
        # not its mode.
        (
            "with fs.open('data/rain.csv', 'rb') as f:\n    df = pd.read_csv(f)",
            ["rain.csv"],
        ),
        ("f = zf.open('rain.csv')", ["rain.csv"]),
        ("f = fsspec.open('gs://bkt/weather.csv').open()", ["weather.csv"]),
        ("f = zf.open('out.csv', 'w')", []),
        ("f = Path('out.csv').open('w', -1)", []),
        # Only the arguments of a write call are skipped, not every line it
        # spans: the frame it is called on, or a read inside its arguments,
        # is still a read.
        (
            "values = (\n    pd.read_csv('weather.csv')\n    .rainfall\n"
            "    .to_numpy()\n)",
            ["weather.csv"],
        ),
        (
            "df = pd.concat([\n    pd.read_csv('a.csv'),\n"
            "    pd.read_csv('b.csv'),\n]).to_csv('out.csv')",
            ["a.csv", "b.csv"],
        ),
        (
            "dates = pd.to_datetime(\n    pd.read_csv('rain.csv')['date'])",
            ["rain.csv"],
        ),
        ("pd.read_csv('a.csv').to_csv('a.csv')", ["a.csv"]),
        ("df.to_csv(os.path.join('out', 'x.csv'))", []),
        ("df.to_csv(f'{d}/x.csv', sep=';')", []),
        # Code that does not parse falls back to a check per line.
        ("%time df = pd.read_csv('x.csv')\ndf.to_csv('y.csv')", ["x.csv"]),
        ("%time f = open('weather.csv')\nopen('z.csv', 'w')", ["weather.csv"]),
    ],
)
def test_files_read(ns, code, expected):
  builder = ns["SessionBuilder"]("probe", ns["T0"]).start("q")
  builder.tool("run_python", {"code": code}, "exit code 0\nok")
  facts = ns["collect_session_facts"](builder.rows, profile=ns["PROFILE"])
  assert [name for _, name in ns["files_read"](facts)] == expected


def test_reference_files_compared_by_name(ns):
  check = ns["reference_source_check"](["data/RAINFALL_2024.csv"])
  facts = ns["collect_session_facts"](
      ns["CASES"]["syn-unclear"], profile=ns["PROFILE"]
  )
  assert check(facts) is None


def _without_spans(rows, event_types=None, span_ids=None):
  """Copies of rows with span_id NULL, like rows the schema allows."""
  copies = []
  for row in rows:
    row = dict(row)
    if (event_types is None or row["event_type"] in event_types) and (
        span_ids is None or row["span_id"] in span_ids
    ):
      row["span_id"] = None
    copies.append(row)
  return copies


_TOOL_EVENTS = ("TOOL_STARTING", "TOOL_COMPLETED", "TOOL_ERROR")


def _facts(ns, rows):
  return ns["collect_session_facts"](
      rows, profile=ns["PROFILE"], reference_answer=ns["REFERENCE_ANSWER"]
  )


def test_reference_source_check_skips_spanless_steps(ns):
  check = ns["reference_source_check"](ns["REFERENCE_FILES"])
  rows = ns["CASES"]["syn-wrong-year"]
  label = check(_facts(ns, rows))
  assert label is not None
  # Its only wrong-file read has no span: no label, and no ValueError.
  assert (
      check(_facts(ns, _without_spans(rows, span_ids={label.span_id}))) is None
  )
  assert check(_facts(ns, _without_spans(rows, _TOOL_EVENTS))) is None


def test_reference_source_check_picks_next_step_with_a_span(ns):
  check = ns["reference_source_check"](ns["REFERENCE_FILES"])
  builder = ns["SessionBuilder"]("two-reads", ns["T0"]).start("q")
  for year in (2022, 2023):
    code = f"df = pd.read_csv('/data/rainfall_{year}.csv')"
    builder.tool("run_python", {"code": code}, "exit code 0\nok")
  rows = builder.answer("4.5").rows
  first = check(_facts(ns, rows))
  assert first.span_id == "two-reads-t06"
  assert "read rainfall_2022.csv" in first.evidence
  # The first wrong-file read has no span: the second one anchors the label.
  second = check(_facts(ns, _without_spans(rows, span_ids={first.span_id})))
  assert second.span_id == "two-reads-t10"
  assert "read rainfall_2023.csv" in second.evidence


def test_sign_scale_check_skips_spanless_steps(ns):
  rows = ns["CASES"]["syn-units"]
  check = ns["sign_or_scale_check"]
  label = check(_facts(ns, rows))
  assert label is not None and label.target_kind == "span"
  # No compute step with a span: the label marks the gap after the run.
  gap = check(_facts(ns, _without_spans(rows, _TOOL_EVENTS)))
  assert gap is not None and gap.target_kind == "gap_after_span"
  assert gap.span_id
  # No row with a span at all: no label, and no ValueError.
  assert check(_facts(ns, _without_spans(rows))) is None


def test_example_checks_on_spanless_tool_rows(ns):
  sessions = {
      sid: _without_spans(ns["CASES"][sid], _TOOL_EVENTS)
      for sid in ("syn-wrong-year", "syn-units")
  }
  judge = ns["ScriptedJudge"](ns["REPLIES"])
  diagnoses = ns["diagnose_sessions"](
      sessions,
      judge,
      profile=ns["PROFILE"],
      tasks=ns["TASKS"],
      references=ns["REFERENCES"],
      context=ns["CONTEXT"],
      checks=ns["CHECKS"],
      exclusions=ns["EXCLUSIONS"],
  )
  # The run reaches the judge. Without tool spans the dossier has no step
  # to cite, so its replies are invalid; the sign check marks the gap.
  assert judge.calls > 0
  assert [(d.session_id, d.outcome) for d in diagnoses] == [
      ("syn-wrong-year", "none"),
      ("syn-units", "engine_only"),
  ]
  assert diagnoses[1].engine.target_kind == "gap_after_span"


def test_check_pitfall(ns):
  assert ns["naive_fires_on_call_cap"] is True
  assert ns["fixed_fires_on_call_cap"] is False


def test_same_family(ns):
  assert ns["same_family_gemini"] is True
  assert ns["same_family_gpt"] is False


def test_openai_adapter_request_shape(ns):
  calls = []

  def post(url, headers, body):
    calls.append((url, headers, body))
    return {"model": "m-1", "choices": [{"message": {"content": "{}"}}]}

  fn = ns["openai_compatible_judge"](
      "https://example.test/v1/", "m", "k", post=post
  )
  assert fn("SYS", "PROMPT", {"type": "object"}) == ("{}", "m-1")
  ((url, headers, body),) = calls
  assert url == "https://example.test/v1/chat/completions"
  assert headers["Authorization"] == "Bearer k"
  assert body["model"] == "m"
  assert [m["role"] for m in body["messages"]] == ["system", "user"]
  assert [m["content"] for m in body["messages"]] == ["SYS", "PROMPT"]
  assert body["response_format"] == {"type": "json_object"}
  assert body["temperature"] == 0
  plain = ns["openai_compatible_judge"](
      "u", "m", "k", json_mode=False, temperature=None, post=post
  )
  plain("S", "P", {})
  assert "response_format" not in calls[-1][2]
  assert "temperature" not in calls[-1][2]


def _outer_select_list(sql: str) -> str | None:
  depth = 0
  for token in re.finditer(r"[()]|\bfrom\b", sql, re.IGNORECASE):
    if token.group() == "(":
      depth += 1
    elif token.group() == ")":
      depth -= 1
    elif depth == 0:
      select_list = sql[: token.start()]
      break
  else:
    return None
  return select_list


def _projected_root_agent_alias(
    sql: str, *, case_sensitive_member: bool = True
) -> str | None:
  """Reads only an AS identifier at depth zero of the outer select list.

  This limited test fake does not understand string literals or comments, so
  quoted parentheses or ``from`` can confuse it.
  """
  select_list = _outer_select_list(sql)
  if select_list is None:
    return None
  member = (
      "root_agent_name" if case_sensitive_member else "(?i:root_agent_name)"
  )
  pattern = (
      rf"(?i:JSON_VALUE)\((?i:attributes),\s*'\$\.{member}'\)\s+"
      r"(?i:AS)\s+([A-Za-z_][A-Za-z0-9_]*)"
  )
  for match in re.finditer(pattern, select_list):
    prefix = select_list[: match.start()]
    if prefix.count("(") == prefix.count(")"):
      return match.group(1)
  return None


def _without_nested_selects(select_list: str) -> str:
  """Removes parenthesized SELECT subqueries from an outer select list.

  This limited test fake does not understand string literals or comments, so
  quoted parentheses can confuse it. A CTE name must be a bare word or
  backtick-quoted without escaped backticks. A bare name needs whitespace
  before AS, while a closing backtick already ends a quoted name. Only the
  bare-name form keeps its older optional RECURSIVE prefix, although BigQuery
  allows WITH RECURSIVE only at the top level of a query.
  """
  chunks = []
  cursor = 0
  index = 0
  while index < len(select_list):
    if select_list[index] != "(" or not re.match(
        r"\s*(?i:SELECT\b|WITH\s+(?:(?:RECURSIVE\s+)?\w+\s+|"
        r"`[^`]+`\s*)AS\s*\()",
        select_list[index + 1 :],
    ):
      index += 1
      continue
    depth = 1
    end = index + 1
    while end < len(select_list) and depth:
      if select_list[end] == "(":
        depth += 1
      elif select_list[end] == ")":
        depth -= 1
      end += 1
    if depth:
      index += 1
      continue
    chunks.append(select_list[cursor:index])
    cursor = end
    index = end
  chunks.append(select_list[cursor:])
  return "".join(chunks)


class _FakeClient:
  project_id, dataset_id, table_id = "p", "d", "agent_events"

  def __init__(self, rows):
    self.rows = rows
    self.calls = []
    self.bq_client = self

  def query(self, sql, job_config=None):
    self.calls.append((sql, job_config))
    return self

  def result(self):
    sql = self.calls[-1][0]
    # This fake supports one root alias: exact-case wins, while any recognized
    # alias suppresses unsupported-projection checks for the full select list.
    projected_root_agent_alias = _projected_root_agent_alias(sql)
    recognized_root_agent_alias = projected_root_agent_alias or (
        _projected_root_agent_alias(sql, case_sensitive_member=False)
    )
    select_list = _outer_select_list(sql)
    if (
        recognized_root_agent_alias is None
        and select_list is not None
        and re.search(
            r"\broot_agent_name\b",
            _without_nested_selects(select_list),
            re.IGNORECASE,
        )
    ):
      raise AssertionError(
          f"unsupported root_agent_name projection: {select_list.strip()}"
      )
    scope_aliases = {
        fixture: _projected_alias(select_list or "", expression)
        for fixture, expression in _SCOPE_PROJECTIONS.items()
    }
    rows = []
    for source in self.rows:
      row = dict(source)
      root_agent = row.pop("_fixture_root_agent")
      if recognized_root_agent_alias:
        row[recognized_root_agent_alias] = (
            root_agent if projected_root_agent_alias else None
        )
      for fixture, alias in scope_aliases.items():
        value = row.pop(fixture, None)
        if alias:
          row[alias] = value
      rows.append(row)
    return rows


# The canonical JSON text of a scope attribute, as the SDK client reads it;
# the fake returns a row's fixture value under the alias of this expression.
_SCOPE_PROJECTIONS = {
    "_fixture_experiment": (
        "NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.experiment_id')),"
        " 'null')"
    ),
    "_fixture_tags": (
        "NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.custom_tags')),"
        " 'null')"
    ),
}


def _projected_alias(select_list, expression):
  """The AS alias of ``expression`` at depth zero of a select list, or None."""
  pattern = re.escape(expression) + r"\s+AS\s+([A-Za-z_][A-Za-z0-9_]*)"
  for match in re.finditer(pattern, select_list):
    prefix = select_list[: match.start()]
    if prefix.count("(") == prefix.count(")"):
      return match.group(1)
  return None


def _row(
    session_id,
    event_id,
    user_id="u",
    root_agent="agent",
    experiment=None,
    tags=None,
    **columns,
):
  row = {
      "session_id": session_id,
      "event_id": event_id,
      "user_id": user_id,
      "_fixture_root_agent": root_agent,
      **columns,
  }
  if experiment is not None:
    row["_fixture_experiment"] = experiment
  if tags is not None:
    row["_fixture_tags"] = tags
  return row


def _query_parameters(config):
  values = []
  for parameter in config.query_parameters:
    if isinstance(parameter, bigquery.ArrayQueryParameter):
      values.append(
          (
              parameter.name,
              "array",
              parameter.array_type,
              parameter.values,
          )
      )
    elif isinstance(parameter, bigquery.ScalarQueryParameter):
      values.append(
          (parameter.name, "scalar", parameter.type_, parameter.value)
      )
    else:
      raise AssertionError(
          f"unsupported query parameter class: {type(parameter).__name__}"
      )
  return values


@pytest.mark.parametrize(
    "sql, expected",
    [
        (
            "SELECT JSON_VALUE(attributes, '$.root_agent_name') "
            "AS _root_agent FROM events",
            "_root_agent",
        ),
        (
            "SELECT JSON_VALUE(attributes, '$.root_agent_name') "
            "AS _root_agent_name FROM events",
            "_root_agent_name",
        ),
        (
            "SELECT JSON_VALUE(attributes, '$.root_agent_name') "
            "as _root_agent\nfrom events",
            "_root_agent",
        ),
        (
            "SELECT JSON_VALUE(ATTRIBUTES, '$.root_agent_name') "
            "AS _root_agent FROM events",
            "_root_agent",
        ),
        (
            "SELECT session_id\nfrom events WHERE EXISTS "
            "(SELECT JSON_VALUE(attributes, '$.root_agent_name') "
            "AS _root_agent FROM nested)",
            None,
        ),
        (
            "SELECT (SELECT JSON_VALUE(attributes, '$.root_agent_name') "
            "AS _x FROM t LIMIT 1) AS y FROM events",
            None,
        ),
        (
            "SELECT JSON_VALUE(attributes, '$.ROOT_AGENT_NAME') "
            "AS _root_agent FROM events",
            None,
        ),
        ("SELECT session_id FROM events", None),
    ],
)
def test_projected_root_agent_alias(sql, expected):
  assert _projected_root_agent_alias(sql) == expected


def test_fake_client_uses_projected_root_agent_alias():
  client = _FakeClient([_row("a", "1", root_agent="root-1")])
  client.query(
      "SELECT JSON_VALUE(attributes, '$.root_agent_name') "
      "AS _root_agent_name FROM events"
  )
  assert client.result() == [
      {
          "session_id": "a",
          "event_id": "1",
          "user_id": "u",
          "_root_agent_name": "root-1",
      }
  ]


@pytest.mark.parametrize(
    "member, expected",
    [("root_agent_name", "root-1"), ("ROOT_AGENT_NAME", None)],
)
def test_fake_client_respects_root_agent_member_case(member, expected):
  client = _FakeClient([_row("a", "1", root_agent="root-1")])
  client.query(
      f"SELECT JSON_VALUE(attributes, '$.{member}') AS _root_agent "
      "FROM events"
  )
  assert client.result() == [
      {
          "session_id": "a",
          "event_id": "1",
          "user_id": "u",
          "_root_agent": expected,
      }
  ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT session_id, EXISTS (SELECT 1 FROM t WHERE "
        "t.root_agent_name IS NOT NULL) AS has_root FROM events",
        "SELECT (SELECT JSON_VALUE(attributes, '$.root_agent_name') "
        "AS _x FROM t LIMIT 1) AS y FROM events",
        "SELECT session_id, (WITH x AS (SELECT 'alpha' AS root_agent_name) "
        "SELECT x.root_agent_name FROM x) AS r FROM events",
        "SELECT session_id, (WITH x AS(SELECT 'alpha' AS root_agent_name) "
        "SELECT x.root_agent_name FROM x) AS r FROM events",
        "SELECT session_id, (WITH `x` AS (SELECT 'alpha' AS root_agent_name) "
        "SELECT `x`.root_agent_name FROM `x`) AS r FROM events",
        "SELECT session_id, (WITH `x`AS (SELECT 'alpha' AS "
        "root_agent_name) SELECT `x`.root_agent_name FROM `x`) AS r "
        "FROM events",
    ],
)
def test_fake_client_ignores_root_agent_in_nested_subquery(sql):
  client = _FakeClient([_row("a", "1")])
  client.query(sql)
  assert client.result() == [
      {"session_id": "a", "event_id": "1", "user_id": "u"}
  ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT JSON_VALUE(attributes, '$.root_agent_name') "
        "_root_agent FROM events",
        "SELECT session_id, LOWER(WITH(r AS JSON_VALUE(attributes, "
        "'$.root_agent_name'), IF(r = '', 'unknown', r))) _root_agent "
        "FROM events",
        "SELECT session_id, `root_agent_name` FROM (SELECT session_id, "
        "JSON_VALUE(attributes, '$.root_agent_name') AS root_agent_name "
        "FROM events)",
        "SELECT session_id, (WITH RECURSIVE `x`AS (SELECT 'alpha' AS "
        "root_agent_name) SELECT `x`.root_agent_name FROM `x`) AS r "
        "FROM events",
    ],
)
def test_fake_client_rejects_unsupported_root_agent_projection(sql):
  client = _FakeClient([_row("a", "1")])
  client.query(sql)
  with pytest.raises(AssertionError, match="unsupported root_agent_name"):
    client.result()


def test_fetch_session_rows_full_sql_without_filters(ns):
  client = _FakeClient([_row("a", "1"), _row("b", "2")])
  rows = ns["fetch_session_rows"](client, ["a", "b"])
  assert rows == {
      "a": [{"session_id": "a", "event_id": "1", "user_id": "u"}],
      "b": [{"session_id": "b", "event_id": "2", "user_id": "u"}],
  }
  ((sql, config),) = client.calls
  assert sql == (
      "SELECT *, JSON_VALUE(attributes, '$.root_agent_name') AS _root_agent,"
      " NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.experiment_id')),"
      " 'null') AS _experiment,"
      " NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.custom_tags')),"
      " 'null') AS _tags"
      " FROM `p.d.agent_events` WHERE session_id IN UNNEST(@session_ids)"
      " AND COALESCE(JSON_TYPE(attributes), 'null') IN ('object', 'null')"
      " ORDER BY session_id, timestamp, span_id, invocation_id, event_type"
  )
  assert _query_parameters(config) == [
      ("session_ids", "array", "STRING", ["a", "b"]),
  ]


def test_fetch_session_rows_full_sql_with_all_filters(ns):
  client = _FakeClient([_row("a", "1", user_id="user-1", root_agent="root-1")])
  start = ns["datetime"](2026, 1, 2, 3, 4, tzinfo=ns["timezone"].utc)
  end = ns["datetime"](2026, 2, 3, 4, 5, tzinfo=ns["timezone"].utc)
  rows = ns["fetch_session_rows"](
      client,
      ["a", "b"],
      start=start,
      end=end,
      user_id="user-1",
      root_agent_name="root-1",
      job_id="job-1",
      import_version="import-1",
  )
  assert rows == {
      "a": [{"session_id": "a", "event_id": "1", "user_id": "user-1"}]
  }
  ((sql, config),) = client.calls
  assert sql == (
      "SELECT *, JSON_VALUE(attributes, '$.root_agent_name') AS _root_agent,"
      " NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.experiment_id')),"
      " 'null') AS _experiment,"
      " NULLIF(TO_JSON_STRING(JSON_QUERY(attributes, '$.custom_tags')),"
      " 'null') AS _tags"
      " FROM `p.d.agent_events` WHERE session_id IN UNNEST(@session_ids)"
      " AND COALESCE(JSON_TYPE(attributes), 'null') IN ('object', 'null')"
      " AND timestamp >= @start AND timestamp < @end"
      " AND user_id = @user_id"
      " AND JSON_VALUE(attributes, '$.root_agent_name') = @root_agent_name"
      " AND job_id = @job_id AND import_version = @import_version"
      " ORDER BY session_id, timestamp, span_id, invocation_id, event_type"
  )
  assert _query_parameters(config) == [
      ("session_ids", "array", "STRING", ["a", "b"]),
      ("start", "scalar", "TIMESTAMP", start),
      ("end", "scalar", "TIMESTAMP", end),
      ("user_id", "scalar", "STRING", "user-1"),
      ("root_agent_name", "scalar", "STRING", "root-1"),
      ("job_id", "scalar", "STRING", "job-1"),
      ("import_version", "scalar", "STRING", "import-1"),
  ]


def test_query_parameters_distinguishes_array_from_scalar():
  array_config = SimpleNamespace(
      query_parameters=[
          bigquery.ArrayQueryParameter("session_ids", "STRING", ["a", "b"])
      ]
  )
  scalar_config = SimpleNamespace(
      query_parameters=[
          bigquery.ScalarQueryParameter(
              "session_ids", "ARRAY<STRING>", ["a", "b"]
          )
      ]
  )

  array_parameters = _query_parameters(array_config)
  scalar_parameters = _query_parameters(scalar_config)

  assert array_parameters == [("session_ids", "array", "STRING", ["a", "b"])]
  assert scalar_parameters == [
      ("session_ids", "scalar", "ARRAY<STRING>", ["a", "b"])
  ]
  assert array_parameters != scalar_parameters


def test_fetch_session_rows_query(ns):
  client = _FakeClient(
      [
          _row("a", "1", experiment='"e"', tags="{}"),
          _row("b", "2"),
          _row("a", "3", experiment='"e"', tags="{}"),
      ]
  )
  start = ns["datetime"](2026, 1, 1, tzinfo=ns["timezone"].utc)
  rows = ns["fetch_session_rows"](client, ["a", "b"], start=start)
  assert [r["event_id"] for r in rows["a"]] == ["1", "3"]
  assert [r["event_id"] for r in rows["b"]] == ["2"]
  assert all(
      not any(
          key.startswith(("_root_agent", "_experiment", "_tags")) for key in r
      )
      for r in rows["a"] + rows["b"]
  )
  ((sql, config),) = client.calls
  assert "FROM `p.d.agent_events`" in sql
  assert "UNNEST(@session_ids)" in sql and "timestamp >= @start" in sql
  assert "@end" not in sql and "@user_id" not in sql
  assert "COALESCE(JSON_TYPE(attributes), 'null') IN ('object', 'null')" in sql
  assert "@job_id" not in sql and "@import_version" not in sql
  assert sql.endswith(
      "ORDER BY session_id, timestamp, span_id, invocation_id, event_type"
  )
  ids, since = config.query_parameters
  assert ids.name == "session_ids" and ids.values == ["a", "b"]
  assert since.name == "start" and since.value == start


def test_fetch_session_rows_user_filter(ns):
  client = _FakeClient([_row("a", "1")])
  ns["fetch_session_rows"](client, ["a"], user_id="u")
  ((sql, config),) = client.calls
  assert "user_id = @user_id" in sql and "@root_agent_name" not in sql
  assert [p.name for p in config.query_parameters] == ["session_ids", "user_id"]


def test_fetch_session_rows_root_agent_filter(ns):
  client = _FakeClient([_row("a", "1")])
  ns["fetch_session_rows"](client, ["a"], root_agent_name="agent")
  ((sql, config),) = client.calls
  assert "JSON_VALUE(attributes, '$.root_agent_name') = @root_agent_name" in sql
  assert "@user_id" not in sql
  assert [p.name for p in config.query_parameters] == [
      "session_ids",
      "root_agent_name",
  ]
  assert config.query_parameters[1].value == "agent"


def test_fetch_session_rows_import_filter(ns):
  client = _FakeClient([_row("a", "1")])
  ns["fetch_session_rows"](client, ["a"], job_id="j", import_version="v1")
  ((sql, config),) = client.calls
  assert "job_id = @job_id" in sql and "import_version = @import_version" in sql
  assert [(p.name, p.value) for p in config.query_parameters[1:]] == [
      ("job_id", "j"),
      ("import_version", "v1"),
  ]


@pytest.mark.parametrize(
    "other, differs",
    [
        ({"user_id": "v"}, "user_id"),
        ({"root_agent": "other_agent"}, "root_agent_name"),
        # #691: two experiments, tag scopes or EvalBench imports that
        # reuse a session id under one user and root agent.
        ({"experiment": '"exp-2"'}, "experiment_id"),
        ({"tags": '{"run":"B"}'}, "custom_tags"),
        ({"job_id": "job-2"}, "job_id"),
        ({"import_version": "v2"}, "import_version"),
    ],
)
def test_fetch_session_rows_refuses_shared_ids(ns, other, differs):
  first = {"experiment": '"exp-1"', "tags": '{"run":"A"}'}
  first.update(job_id="job-1", import_version="v1")
  client = _FakeClient(
      [
          _row("a", "1", **first),
          _row("a", "2", **{**first, **other}),
          _row("b", "3", **first),
      ]
  )
  with pytest.raises(ValueError, match=r"\['a'\]") as raised:
    ns["fetch_session_rows"](client, ["a", "b"])
  assert f"'a': {differs})" in str(raised.value)


def test_fetch_session_rows_keeps_one_scope(ns):
  scope = {"experiment": '"exp-1"', "tags": '{"run":"A"}'}
  scope.update(job_id="job-1", import_version="v1")
  client = _FakeClient([_row("a", "1", **scope), _row("a", "2", **scope)])
  rows = ns["fetch_session_rows"](client, ["a"])
  assert rows == {
      "a": [
          {
              "session_id": "a",
              "event_id": eid,
              "user_id": "u",
              "job_id": "job-1",
              "import_version": "v1",
          }
          for eid in ("1", "2")
      ]
  }


@pytest.mark.parametrize(
    "scopes",
    [
        # #691 review: rows with no experiment and no tags are shared
        # conversation rows of the run, as the SDK client resolves them
        # (client._scope_subgroups); '{}' and a missing payload are the same.
        [{}, {"tags": '{"run":"A"}'}, {"tags": '{"run":"A"}'}],
        [{"tags": "{}"}, {}],
        [{}, {"experiment": '"e1"'}],
        [{}, {"experiment": '"e1"', "tags": '{"run":"A"}'}],
        # An untagged row of an experiment belongs to its tagged run.
        [{"experiment": '"e1"'}, {"experiment": '"e1"', "tags": '{"run":"A"}'}],
        # Key order does not make another payload.
        [{"tags": '{"a":"1","b":"2"}'}, {"tags": '{"b":"2","a":"1"}'}],
    ],
)
def test_fetch_session_rows_keeps_shared_rows(ns, scopes):
  client = _FakeClient(
      [_row("a", str(i), **scope) for i, scope in enumerate(scopes)]
  )
  rows = ns["fetch_session_rows"](client, ["a"])
  assert [row["event_id"] for row in rows["a"]] == [
      str(i) for i in range(len(scopes))
  ]


@pytest.mark.parametrize(
    "scopes, differs",
    [
        # Shared rows do not merge two experiments or two tag payloads.
        (
            [{"experiment": '"e1"'}, {}, {"experiment": '"e2"'}],
            "experiment_id",
        ),
        ([{"tags": '{"run":"A"}'}, {}, {"tags": '{"run":"B"}'}], "custom_tags"),
        # A tagged row without an experiment is a run of its own.
        (
            [{"experiment": '"e1"'}, {"tags": '{"run":"A"}'}],
            "experiment_id, custom_tags",
        ),
        # Shared rows are shared within one user, not across users.
        ([{}, {"user_id": "v", "tags": '{"run":"A"}'}], "user_id, custom_tags"),
    ],
)
def test_fetch_session_rows_refuses_runs_with_shared_rows(ns, scopes, differs):
  client = _FakeClient(
      [_row("a", str(i), **scope) for i, scope in enumerate(scopes)]
  )
  with pytest.raises(ValueError, match=r"\['a'\]") as raised:
    ns["fetch_session_rows"](client, ["a"])
  assert f"'a': {differs})" in str(raised.value)


def test_fake_client_projects_scope_aliases():
  client = _FakeClient([_row("a", "1", experiment='"e"', tags="{}")])
  client.query(
      "SELECT *, "
      + _SCOPE_PROJECTIONS["_fixture_experiment"]
      + " AS _e, "
      + _SCOPE_PROJECTIONS["_fixture_tags"]
      + " AS _t FROM events"
  )
  assert client.result() == [
      {
          "session_id": "a",
          "event_id": "1",
          "user_id": "u",
          "_e": '"e"',
          "_t": "{}",
      }
  ]
  client.query("SELECT * FROM events")
  assert client.result() == [
      {"session_id": "a", "event_id": "1", "user_id": "u"}
  ]


def _live_cell():
  (source,) = [
      "".join(c["source"])
      for c in _cells("code")
      if "".join(c["source"]).startswith("if USE_LIVE_JUDGE:")
  ]
  return source


def _run_live_cell(
    ns,
    monkeypatch,
    judge_error=None,
    backend=None,
    sids=("syn-wrong-year", "syn-abort"),
    **settings,
):
  """Runs section 7's live cell on synthetic sessions with a fake Client.

  The fetch query returns the synthetic rows; the judge query raises
  ``judge_error``. ``backend`` replaces BigQueryJudgeBackend.from_client,
  and ``settings`` the cell's LIVE_* values.
  """
  import bigquery_agent_analytics

  sids = list(sids)
  created = []

  class LiveClient(_FakeClient):

    def __init__(self, **kwargs):
      super().__init__(
          [
              {**row, "_fixture_root_agent": None}
              for sid in sids
              for row in ns["CASES"][sid]
          ]
      )
      self.kwargs = kwargs
      self.endpoint = self.connection_id = None
      created.append(self)

    def query(self, sql, job_config=None):
      if "UNNEST(@session_ids)" not in sql:
        raise judge_error
      return super().query(sql, job_config)

  monkeypatch.setattr(bigquery_agent_analytics, "Client", LiveClient)
  live = dict(ns)
  live.update(USE_LIVE_JUDGE=True, LIVE_FAILED_SESSIONS=sids, LIVE_START=None)
  live.update(settings)
  if backend is not None:
    live["BigQueryJudgeBackend"] = SimpleNamespace(
        from_client=lambda client, **kwargs: backend
    )
  out = io.StringIO()
  with contextlib.redirect_stdout(out):
    exec(compile(_live_cell(), "live", "exec", dont_inherit=True), live)
  (client,) = created
  return client, out.getvalue()


def test_live_cell_prints_judge_error(ns, monkeypatch):
  _, printed = _run_live_cell(
      ns, monkeypatch, judge_error=RuntimeError("403 Vertex AI API disabled")
  )
  lines = printed.splitlines()
  assert lines[0] == "judge: gemini-2.5-flash"
  assert lines[1].startswith("syn-wrong-year none None judge=error ")
  assert lines[2] == "  judge error: RuntimeError: 403 Vertex AI API disabled"
  assert lines[3].startswith("syn-abort engine_only None judge=error ")
  assert lines[4] == lines[2]


def test_live_cell_prints_invalid_reply(ns, monkeypatch):
  from bigquery_agent_analytics.failure_judge import CallableJudgeBackend

  backend = CallableJudgeBackend(lambda s, p, o: "not json", model_id="j")
  _, printed = _run_live_cell(ns, monkeypatch, backend=backend)
  lines = printed.splitlines()
  assert lines[1].startswith("syn-wrong-year none None judge=invalid j ")
  assert lines[2].startswith("  judge invalid: ")
  assert len(lines[2]) > len("  judge invalid: ")


def test_live_cell_prints_scripted_judge_status(ns, monkeypatch):
  _, printed = _run_live_cell(
      ns, monkeypatch, backend=ns["ScriptedJudge"](ns["REPLIES"])
  )
  lines = printed.splitlines()
  assert len(lines) == 3
  assert lines[1].startswith("syn-wrong-year judge_only None judge=labeled ")
  assert lines[2].startswith("syn-abort agreed tool blockers judge=labeled ")


def test_live_cell_prints_excluded_reason(ns, monkeypatch):
  _, printed = _run_live_cell(
      ns,
      monkeypatch,
      backend=ns["ScriptedJudge"](ns["REPLIES"]),
      sids=["syn-reference-doubt"],
      LIVE_EXCLUSIONS=ns["EXCLUSIONS"],
  )
  lines = printed.splitlines()
  assert len(lines) == 3
  assert lines[1].startswith(
      "syn-reference-doubt excluded None judge=excluded "
  )
  assert lines[2] == "  judge excluded: reference_wrong"


def test_live_cell_passes_location(ns, monkeypatch):
  client, _ = _run_live_cell(ns, monkeypatch, judge_error=RuntimeError("x"))
  assert client.kwargs == {
      "project_id": ns["PROJECT_ID"],
      "dataset_id": ns["DATASET_ID"],
      "table_id": ns["LIVE_TABLE_ID"],
      "location": ns["LOCATION"],
  }
  assert ns["LOCATION"] == "US"
  (approval,) = [
      line
      for line in "".join(
          "".join(c["source"]) for c in _cells("markdown")
      ).split("\n- ")
      if line.startswith("**Approval.**")
  ]
  assert "`LOCATION`" in approval


def test_notebook_completes(ns):
  assert "Notebook complete!" in ns["__stdout__"]
