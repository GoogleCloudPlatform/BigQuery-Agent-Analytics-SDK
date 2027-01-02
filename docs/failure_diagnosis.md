# Failure diagnosis: rules, an LLM judge, and when to trust them

**Notebook:** [examples/failure_diagnosis_demo.ipynb](../examples/failure_diagnosis_demo.ipynb)
walks through every step on synthetic sessions, offline.

RFC #435 asks which of the eight G1-frozen categories explains a failed
session, and at which span. Four modules answer it. Only the judge's
backend calls a model; everything else is offline and deterministic.

| Module | Reads | Gives |
| --- | --- | --- |
| `rule_taxonomy` | the session's `agent_events` rows | `RuleFailureLabel`s from fixed rules (4 categories built in, more through `checks`) |
| `session_dossier` | the same rows | a plain-text dossier with numbered steps |
| `failure_judge` | dossiers, a rubric, a backend (BigQuery built in) | a validated `JudgeFailureLabel` per session |
| `failure_diagnosis` | both | a `SessionDiagnosis`: accepted when both agree |

A fifth module, `issue_store`, stores diagnoses in BigQuery, and which
sessions were checked. See [Track recurring failures](#track-recurring-failures)
and [Record every checked session](#record-every-checked-session).

## Quick start

```python
from bigquery_agent_analytics import Client
from bigquery_agent_analytics.failure_diagnosis import diagnose_failed_session
from bigquery_agent_analytics.failure_judge import BigQueryJudgeBackend
from bigquery_agent_analytics.rule_taxonomy import ToolProfile

client = Client(project_id="my-project", dataset_id="agent_analytics")
backend = BigQueryJudgeBackend.from_client(client)  # gemini-3.8-flash
profile = ToolProfile(compute_tools={"run_python"}, purpose_arg="purpose")

diagnosis = diagnose_failed_session(rows, backend, profile=profile,
                                    reference_answer="42.5")
if diagnosis.accepted:
  print(diagnosis.failure_category, diagnosis.span_id)
else:
  print(diagnosis.outcome)  # disagreed, judge_only, ... : review it
if diagnosis.same_family:
  print("the judge is from the agent's own model family")
```

`rows` are the session's raw `agent_events` rows, as
`label_failed_session_rules` takes them. For many sessions, build the
dossiers with `dossier_from_events` and call `judge_failed_sessions`
once; the backend sends them as one batch. Then call `combine_diagnosis`
per session, with `context_applied=True` if you passed a reference answer
or private context.

## Backends

A backend only sends prompts and returns the raw text and the model that
answered. Building the dossier, wrapping it as untrusted input,
validating the reply and checking the quote are shared code that runs
the same way on every backend.

- **`BigQueryJudgeBackend`** (built in; start here) keeps trace text in the project.
  - A Gemini endpoint runs through `AI.GENERATE`, with an optional
    `connection_id` and the reply schema as `output_schema`. The
    endpoint can be a model name (`gemini-3.8-flash`), a Vertex AI
    `https://` URL or a complete `projects/.../models/...` resource name.
  - `AI.GENERATE` only accepts Gemini endpoints. To judge with another
    model family and stay in BigQuery, create a remote model over a
    partner or open model and pass `endpoint="project.dataset.model"`
    (a project id holds `.` only in a domain prefix, as in
    `example.com:project`); that runs through `ML.GENERATE_TEXT`. `max_output_tokens` defaults
    to 4096 there (the most partner and open models take) and to 8192
    for `AI.GENERATE`.
  - BigQuery takes the endpoint and connection only as string literals,
    so the backend validates them when it is created and raises
    `ValueError` for anything else. The settings are read-only after
    that. The trace text and prompts are always query parameters.
  - One query answers a batch, split when its request body would exceed
    `max_request_bytes`. The body is sized as the client sends it,
    including the client's `default_query_job_config` and the SDK
    labels. A single request over the limit is not sent; it gets an
    error reply. If a BigQuery job-construction or serialization helper
    raises `AttributeError` or `TypeError` during sizing, the affected
    requests also get an error reply without being sent. The reply includes
    the exception class name and installed `google-cloud-bigquery` version.
- **`CallableJudgeBackend`** wraps `fn(system, prompt, output_schema)`
  for a judge outside BigQuery. It returns the text, or
  `(text, model_id)`. The SDK adds no provider dependency.

## The dossier

- Steps are `ToolStep.index`, so "step 4" means the same call in a rule's
  evidence and in the judge's answer. `SessionDossier.steps` maps each
  citable step to its `span_id`; a step whose rows have no `span_id` is
  shown but cannot be cited.
- It holds no rule output and no existing label. `build_session_dossier`
  takes no label argument.
- Untrusted text (the task, code, tool output, the final response) cannot
  add a step, cannot close a code fence early, cannot fake a cut marker,
  and cannot close the `<trace_data>` tag the judge prompt wraps the
  dossier in. The agent's `purpose`, the tool name and the event type of
  a run-ending error stay on one line.
- `SessionDossier.quotable` holds the ranges of the values taken from
  the session or the caller (the task, expected answer, context values,
  error messages, each step's purpose, arguments, code and result, and
  the final response). Headings, labels, tool and event names, fences
  and cut markers are outside them, and so are the newlines or ` | `
  between the text parts of a message or a model turn and the
  producer's `...[TRUNCATED]` mark, wherever a value holds it. For a
  user message logged as a `text_summary` plus `content_parts` (the ADK
  plugin joins the text parts and function response labels with ` | `;
  images and files, including an inline `text/plain` file, are only in
  the parts), the text parts are found in the summary and the labels
  are outside the ranges. A `text` value that exactly matches `text_summary`
  is also aligned against `content_parts`. A summary that does not match
  its parts in exactly one way (code entries, for example) is one value.
- The task defaults to the user message of the last turn: the run's own
  message, else the last one without an `invocation_id` between the
  previous run and the start of this one, so a message logged without an
  id still opens its turn. A message that carries another run's id is
  never used; a run with no message in its turn has no task text.
- Results over `max_result_chars` and code over `max_arg_chars` are cut
  with a `[cut: N of M chars shown]` marker. Over `max_total_chars`, the
  bodies of middle steps are dropped first; every step header stays. The
  task, expected answer, context and final response are cut only by
  `max_result_chars`.
- `task`, `reference_answer` and `context` add what only the caller
  knows. Benchmark-specific notes (for example that a reference answer is
  known to be wrong) belong in `context` or in the rubric.

## The judge

The system prompt states the trust boundary, the reply format and the
rubric (`DEFAULT_RUBRIC`, adapted from the AgentForensics labeling guide;
pass `rubric=` to use your own). A reply becomes a label only when:

- it is one JSON object (a single fenced block is accepted);
- the category is a frozen name, and `unknown` gives status `unknown`
  with no label;
- the step is one the dossier numbers and can cite; a `span` label needs
  one; a `gap_after_span` label without one anchors to the run's last row;
- a `judgement call` names a `runner_up` category other than the primary
  one and gives a rationale;
- `evidence_quote` (8 to 200 characters, at least four letters or
  digits) lies inside one of `SessionDossier.quotable`, with whitespace
  runs compared equal and the dossier's zero-width spaces ignored. A quote of a heading, a label or part of a cut
  marker, or one that runs across two values, never passes. Every
  occurrence is tried, so a quote that also appears in the session
  title still matches the task. `quote_location` says where the match
  is (a step, or a section such as `task`, `context` or
  `final_response`).

A rejected reply, including one that is not JSON or is nested too
deeply to decode, is sent back with the reason, up to `max_attempts`
replies. The reason never repeats the reply's own text, and the reply
is shown as data, cut to 4,000 characters, after it. Backend errors are not retried. `exclusions` lets the judge set
a run aside instead of labeling it (for example a known-bad reference
answer); it is empty by default.

Every result and label records `judge_model`, the model that answered
(the backend's endpoint when the model did not say), and
`judge_id = "<judge_model>:<prompt hash>"`. The hash covers the system
prompt, the taxonomy version and the dossier format, so a cache keyed on
`(judge_id, dossier.digest)` never mixes prompts.

## The combined rule

| Outcome | When | Accepted |
| --- | --- | --- |
| `excluded` | the judge excluded the run | no |
| `agreed` | the rules' primary label and the judge name the same category | yes |
| `disagreed` | both labeled it, with different categories | no |
| `engine_only` | only the rules labeled it | no |
| `judge_only` | only the judge labeled it | no |
| `none` | neither did | no |

An accepted diagnosis takes the judge's span and target kind;
`anchors_agree` says whether the rules' label is on the same span of the
same trace (two gap labels count as agreeing). Only the rules' primary label is compared;
the others are in `engine_secondary`.

A judge from the agent's own model family tends to share its blind
spots. `agent_models` lists the models on the session's `LLM_REQUEST`
rows (`attributes.model`), and `same_family` is True when the judge's
model is from one of their families, False when every agent model's
family is known and the judge's is not among them, and None otherwise
(`model_family()` knows the common ones; a remote model reference is
unknown). The flag
is for review and does not change `accepted`.

## Share failure evidence

`build_evidence_packet` returns JSON and Markdown strings for one to three
examples. It makes no model calls and writes nothing. Use the **same inputs**
as the diagnosis, including the reference answer and any private context.
If the diagnosis records private inputs but the dossier has neither section,
the builder raises `ValueError`. A primary rule that requires a reference
also needs the reference section.
In this example, `trace` is the single resolved trace for the quick start's
`rows`, obtained with `client.get_session_trace`.

```python
from bigquery_agent_analytics.evidence_packet import EvidenceExample
from bigquery_agent_analytics.evidence_packet import build_evidence_packet
from bigquery_agent_analytics.session_dossier import dossier_from_events

dossier = dossier_from_events(rows, profile=profile, reference_answer="42.5")
if trace.identity is None or trace.scope is None:
  raise ValueError("Resolve one session and scope before exporting evidence")
packet_json, packet_md = build_evidence_packet(
    [EvidenceExample(diagnosis, dossier, trace.identity, scope=trace.scope)],
    title="Wrong rainfall calculation",
    test_steps="Replay the session against the same dataset.",
)
```

The categorical results table's `identity_key` depends on the session ID,
user ID, `root_agent_name` and exact scope. Reuse the resolved identity and
scope to preserve experiment and custom labels. Omitting `scope` uses
`TraceScope()`, suitable only for a run with no experiment or labels.
The packet leaves out the user ID. `evaluate_categorical` only populates
`identity_key` when you supply `per_session_context`. Rows with a null
key cannot be joined to a packet by that field.

`failure_step` describes the accepted diagnosis. `gap_after_span:2` means
the failure followed step 2. A bare `gap_after_span` anchors the gap to
the last row of the run. The quote is checked separately
against the dossier and can come from another step or the final response.
Missing fields read `not provided`. A reference or context section also
withholds the judge's rationale and the rule's evidence, since either
can repeat those inputs.

**Both formats can contain customer data.** The packet checks free text
for repetitions of known private values, including lines, JSON strings,
numbers and keys containing digits, spaces, non-ASCII characters or
punctuation other than underscores. Plain schema keys like `mean` and
nested booleans and nulls are skipped. A top-level boolean answer still
counts. In both private inputs and quoted JSON, the check covers the
original and parsed spellings of numbers, including in newline-delimited
JSON. It also compares numeric tokens in partial quotes and records
joined by whitespace, so a reference of `1234.5` matches `1234.50` and
`1.2345e3`.

A private value can also contain an amount. For example, `42.5 mm` and
`$42.5` both hide `Observed 42.50`. The packet still checks every private
literal, including timestamps, addresses and text containing a comma.
This can hide extra evidence. For example, `5 mm` occurs literally in
`12.5 mm`. A separate bare `5` can also hide the first column of `5,000`.

A hyphen can start a range or separate a label from an
amount. The check conservatively compares magnitudes, so either sign
can match. A plain hyphen between two digits can also be part of an
identifier, so a private `50-100` or `$50-100` does not hide `Paid 100`.
A range does hide it with an en dash, as in `50–100`, or with a space or
a currency next to the hyphen, as in `50 - 100` and `$50-$100`. Exponent
signs still matter. Padded integer fields like
`05` in `10:05` are skipped by this numeric check. It handles
`0012.50` and leading-dot fractions such as `.50`. Grouping remains
significant. A private `1,234.50` matches `1,234.5`, while `1234567`
does not match `1,234,567`. For CSV with a header of plain column names
like `order_id`, the check compares amounts in each cell, including
quoted cells spanning multiple lines and CSV inside JSON strings. The
fields in `.75,100` can match `0.75` and `100` in a list without
implying an amount of `75,100`.

A price without quotes can give a row more fields than its header. In
`101,000,$5,250` below `order_id, amount, total`, the check reads the price
as one amount. In `$45,120` below `price, qty`, each column has a field, so
`45` and `120` are private. A first line such as `Paris, France` can be a
header or prose. Below it, `Total €5,250` is also read both ways, but
`Total €5,000` is one amount because `000` is rarely a field of its own.
A currency code in capitals can touch the number, as in `USD5,000`. Other
prefixes, as in `SKU101`, make the number part of an identifier.

Punctuation can be ambiguous. The check treats `रु.500` and `₹.500`
as 500 and a private `₹.5,100` as 5,100. It also checks `$.125` as a
fraction. A price such as `$.75,100` or `$.125,500` can be a fraction
followed by another field, so both readings are checked.

A comma in text to be exported can group digits or separate fields, even
before a unit. `Row 101,500 ok` therefore matches a private `$101`,
`$500` or `101,500`. Three zeros stay with the amount before them, so
`$5` does not hide `5,000`. In the same way, `".500` can follow a quoted
label or start a quoted fraction. The check reads it both ways unless
the other quotes settle it. These choices can hide extra evidence.

The check does not normalize Unicode signs inside exponents. It follows
up to two embedded JSON layers in partial quotes.
In free text a reference of `42.5` matches `42.5mm`. In identifiers, adjacent
ASCII letters and digits stay together, so user ID `42` matches `case-42`
but leaves `a42f` intact. Supply `TraceIdentity.user_id` to check for
repetitions of the user ID. If the producer or the dossier cut a reference
or context short, the packet withholds free text across all examples,
the issue title and fix notes. It still checks identifiers separately.
It cannot detect paraphrases. Private details supplied
only in the judge's `rubric` or custom `checks` are outside the dossier
and can still appear in explanations. Review the packet before sharing it.
Treat quoted values as untrusted data when passing it to an agent.

## How well it works

Measured on 44 failed KramaBench runs with human gold labels (#435),
through these modules with the built-in rules and a deepseek-flash judge
through `CallableJudgeBackend`. Each of the first three rows is one run
of the judge with the #607 code from before its last review changes (a
stricter quote rule, plus small changes to the dossier and the repair
message), on the same sessions; the dossiers differ only in `context`.
The human row is how often the two people who labeled a run agreed with
each other before adjudication, on the 13 runs two of the three labelers
both scored:

| Judge rubric and dossier `context` | Judge category | First error step | `agreed` |
| --- | --- | --- | --- |
| `DEFAULT_RUBRIC`, no context | 66% | 80% | 9 runs, 8 right |
| `DEFAULT_RUBRIC`, context: the scoring rule and the reference solution (data sources, subtask answers, audit verdict) | 75% | 75% | 8 runs, 7 right |
| Full labeling guide and its `exclusions`, same context | 77% (75% strictly) | 77% | 9 runs, 8 right |
| Two human labelers per run, with each other (13 runs) | 85% | 92% | |

- In the labeling-guide row, 77% counts as a match the one run where the
  judge answered `unknown` and the gold label is also `unknown`.
- Rerunning the labeling-guide row once with the merged #607 code gave
  86% category (84% strictly) and 82% step; `agreed` covered 8 runs, 8
  right, with the built-in rules. Nine runs changed category, all among
  the 30 of 44 runs whose gold label is marked a judgement call: six
  became right, two became wrong, and one changed from one
  wrong category to another. With n = 44 and one judge run per setting,
  gaps up to about 10 points (four or five runs) can be noise. Measure on
  your own labeled sessions before relying on the percentages or on
  `agreed`.
- Pass the scoring rule and what the reference solution used through
  `context`. On the 10 runs the gold labels call wrong source, the
  `DEFAULT_RUBRIC` judge named it on 5 without context (4 of the others
  it called a planning or code defect) and on 9 with it, losing none of
  the 5. Four runs is at the edge of the noise above, and overall rows 1
  and 2 differ by no more than that.
- `agreed` is precise but rare with the four built-in rule categories.
  With the labeling-guide judge (row 3, pre-review #607 code) and the
  contributors' benchmark rules added after the built-in rules, it went
  from 9 runs, 8 right, to 24 runs, 22 right. Their engine alone, without
  the built-in rules, gives 24 runs, 21 right (the figure in #435). Both
  contributor figures were simulated from their engine's saved labels,
  not run through `checks=`; on the merged-code rerun they were 23 runs,
  23 right, and 22 runs, 22 right. Add `checks` for your benchmark to
  raise coverage. A check is a function of `SessionFacts` that returns
  `None` or `RuleFailureLabel`s built with `facts.label(...)`. Checks run
  after the built-in rules and never replace their primary label; among
  checks, list order is precedence. The notebook's section 5 shows two,
  and a common pitfall.

## Track recurring failures

`issue_store` keeps diagnoses in BigQuery and gives a recurring failure an
ID that stays the same across runs. It adds three tables and a view to the
client's dataset:

| Name | Holds |
| --- | --- |
| `agent_issue_evidence` | one row per recorded diagnosis; rows are only added |
| `agent_issues` | one row per issue: ID, matching fields, title, definition |
| `agent_issue_events` | what you decided about an issue, and its fixes; rows are only added |
| `agent_issues_summary` (view) | each issue's `first_seen`, `last_seen`, `session_count`, `status`, `resolved_by` and `reopened_count` |

```python
from bigquery_agent_analytics.issue_store import create_issue
from bigquery_agent_analytics.issue_store import DiagnosedSession
from bigquery_agent_analytics.issue_store import record_diagnoses

# The resolved trace of the quick start's `rows`. `get_session_trace` and
# `get_trace_by_selector` set `identity` and `scope`; `get_trace` does not.
trace = client.get_session_trace(diagnosis.session_id)
(recorded,) = record_diagnoses(client, [
    DiagnosedSession(
        diagnosis,
        rows,
        identity=trace.identity,
        scope=trace.scope,
        context_applied=True,  # the quick start passes a reference answer
    )
])
if recorded.fields:
  issue_id = create_issue(client, recorded.fields, title="Fetch gives up")
else:
  print(recorded.match_status, recorded.match_reason)
```

**Four shared fields are a shared symptom, not a proven cause.** An issue
collects sessions with the same root agent, failure category, rule ID and
tool. Two different bugs can look alike in all four, so read the sessions
before treating them as one problem.

- **What can match.** Only a diagnosis that is `accepted` with
  `anchors_agree` true. The others are stored with `match_status`
  `waiting` and a `match_reason`: the outcome, `anchors_disagree`,
  `root_agent_unknown`, `rule_unknown` or `tool_unknown`. Sessions the judge
  excluded are `excluded`. Few failures match at first; custom `checks`
  raise that.
- **The tool.** `tool_status` is `tool` when the failure is on a tool call,
  and `tool` holds its name. It is `none` when the step is not a tool call,
  and for a `gap_after_span` failure, since a gap blames no step. When the
  rules and the judge name the same step but not the same target kind, the
  rule's counts, so the judge's choice cannot split one failure in two. It
  is `unknown`, which never matches, when the rows do not have the step,
  the call has no tool name, or calls of different tools share its span.
- **Which session counts.** `identity_key` is the key of
  `categorical_results`: session ID, user, root agent and scope. Pass the
  resolved trace's identity and scope. The rows are checked by the rules
  that resolved the trace, and the call is refused if one belongs to
  another. A null or empty user or root agent is a value of its own, and
  `attributes` without a `root_agent_name` means a null one, as in BigQuery.
  Only a column the rows don't have, `user_id` or `attributes`, is not
  compared. Rows with neither an experiment
  nor tags are shared by all runs of the identity. Rows with tags but no
  experiment belong to a run without an experiment.
- **Which diagnosis counts.** The one made from the most of the session: the
  latest `session_time`, then the latest `diagnosed_at`, then the one stored
  last. So a batch that saw only the start of a session doesn't replace one
  that saw more, even if it finishes last. If the one that counts is waiting
  or excluded, the session leaves its issue. `diagnosed_at` defaults to the
  time of the call, so set it when you record older diagnoses.
- **Times.** `first_seen` and `last_seen` are failure times, not diagnosis
  times: when the blamed tool call ended, or the run's last row when no
  step is blamed. All are stored in UTC, and a row time without a time zone
  is read as UTC.
- **Issues.** The ID is a hash of the four fields. The view matches issues
  with evidence, so a new issue also covers failures recorded before it.
  Creating an issue again writes nothing and returns the same ID; its
  title and definition stay as they were. Two calls at the same moment can
  each store a row for one new issue. The view shows only the first.
- **Tables and view.** Both functions create them when they are missing and
  never change them. Drop the view to get a newer SDK version's definition,
  such as the `status` column. A view holds no rows, so no data is lost, but
  access that was granted on the view itself has to be granted again.
- **Text.** With `context_applied=True` the rule's evidence and the judge's
  rationale and quote are not stored, because they can repeat the reference
  answer or private context. `diagnose_failed_session` notes on the
  diagnosis that it was given either, and `False` does not override that.
  Set it when you call `combine_diagnosis` yourself, and as well when
  `task`, `rubric` or `checks` hold private details. Otherwise these
  columns can hold customer data. Default titles and definitions use only
  the matching fields; text you pass to `create_issue` is stored as given.

## Record what you decided

An issue that is not a problem should not come back in every list, and a fix
can only be judged if you know when it reached production. Record both on the
issue:

```python
from datetime import datetime, timezone

from bigquery_agent_analytics.issue_store import list_issues
from bigquery_agent_analytics.issue_store import record_fix
from bigquery_agent_analytics.issue_store import set_issue_status

set_issue_status(
    client,
    issue_id,
    "in_progress",
    reason="The page host drops slow requests.",
    person_name="Ana",  # stored only because it is passed
)
record_fix(
    client,
    issue_id,
    url="https://github.com/acme/agent/pull/7",
    deployment="support-2026-03-02",
    deployed_at=datetime(2026, 3, 2, 9, 30, tzinfo=timezone.utc),
    agent_version="2.1",  # if you know it
)
for issue in list_issues(client):
  print(issue.status, issue.session_count, issue.title)
  fixes = {fix.deployment: fix for fix in issue.fixes}
```

| `status` | Meaning |
| --- | --- |
| `open` | nobody has decided anything yet, or the issue was reopened |
| `in_progress` | someone is working on it |
| `resolved` | it is fixed; `decided_by` says whether a `person` or a `production_check` found so |
| `not_an_issue` | it is not a problem; `list_issues` leaves it out |

Say five sessions match an issue and you mark it `not_an_issue`. Three more
match the next day. `list_issues(client)` still leaves the issue out, and
`agent_issues_summary` shows it with 8 sessions. Pass
`include_not_an_issue=True` to list it too.

**`deployed_at` is when the change reached production, not when it was
merged.** A change can wait for days between the two, and sessions that fail
in that time ran without the fix. With the merge time they would look like
failures of the fix. The SDK can't tell the two apart, so take the time from
your deployment, not from the pull request. Without `deployed_at` the call is
refused.

`agent_issue_events` has one row per event:

| Column | Holds |
| --- | --- |
| `event_id`, `issue_id`, `event_type` | a hash of the event, its issue, and `status` or `fix` |
| `status`, `reason`, `decided_by`, `person_name`, `decided_at` | a status event; null for a fix |
| `change_url`, `deployment`, `deployed_at`, `agent_version` | a fix; null for a status event, but for the `deployment` of one that [`update_issue_from_check`](#close-and-reopen-an-issue-from-a-check) wrote when it closed the issue |
| `created_at` | when the call that wrote the row was made |

- **Which status counts.** The one with the latest `decided_at`, which
  defaults to the time of the call. On equal times it is the first of `open`,
  `in_progress`, `resolved` and `not_an_issue`, regardless of which was stored
  first. So a tie never hides an issue. To correct a decision, record a later
  one.
- **Whose clock.** The time of the call is read from the computer that makes
  it, not from BigQuery. If the clocks of two computers differ, the earlier of
  two decisions can count as the latest. Pass `decided_at` from one clock when
  the order matters.
- **The same event twice.** An event is the same when all its values are,
  `decided_at` or `deployed_at` included. Recording it again writes nothing.
  Two calls at the same moment can each store a row, and it still counts once.
  Pass `decided_at` if you may repeat a call: without it, each call is a
  decision of its own.
- **Several fixes.** An issue can have many, and `deployment` selects one. A
  second fix of the issue under the same name is refused if any value differs.
  If two such calls run at the same moment, both can be stored. `list_issues`
  then shows the one with the earlier `created_at`, which is also the time of
  the call. One deployment can fix several issues.
- **A fix with a wrong value.** Events are never changed, so a fix recorded
  with the wrong `deployed_at` stays, and its name is taken. Record it again
  with the right time and a new name, such as `support-2026-03-02-corrected`,
  and select it by that name. `fixes` still has the wrong one too, so don't
  take the first or the last of them.
- **A fix does not change the status.** Nothing is closed or reopened unless you
  [ask for it](#close-and-reopen-an-issue-from-a-check).
- **What is refused.** An issue ID that `create_issue` did not store, a blank
  reason, a status that is not in the table above, a time without a time zone,
  a time in the future, and a `url` that is not an `https://` or `http://` link
  with a host.
- **Names.** `person_name` is never read from credentials. BigQuery's own job
  history still shows which account ran a query. `reason` is stored as given.
- **An older view.** If `agent_issues_summary` was created before it had a
  `status`, a `resolved_by` or a `reopened_count`, both functions log a warning
  and leave it as it is. `list_issues` doesn't read the view, so it shows them
  either way. If the view can't
  be looked up, for example without `bigquery.tables.get`, that is also only
  logged, and the event is stored.
- **What it sends.** `list_issues` only reads, so it needs no right to create
  tables. It sends one query. If the dataset has no `agent_issue_events` yet,
  it sends a second one without that table, and every issue is `open` and has
  no fix. The other two first create what is missing and look up the view's
  columns, and then send one `INSERT`. If that adds no row, they ask why, and
  try once more if the issue was created in the meantime.
  The tables have no partitions, so each query reads the columns it needs in
  full.

## Record every checked session

The issue tables hold only failures. To say that a failure stopped, you also
need the sessions that came back clean, and those whose check never finished.
`record_checked_sessions` adds one row per checked session:

```python
from bigquery_agent_analytics.issue_store import CheckedSession
from bigquery_agent_analytics.issue_store import record_checked_sessions

(checked,) = record_checked_sessions(client, [
    CheckedSession(
        rows,
        identity=trace.identity,
        scope=trace.scope,
        failed=True,          # what your own check says
        diagnosis=diagnosis,  # leave out for a session that passed
        agent_version="2.1",  # if you know it
    )
])
print(checked.result)
```

| `result` | Meaning |
| --- | --- |
| `passed` | your own check found no failure (`failed=False`) |
| `failed_clear` | failed, and `record_diagnoses` would store it as `matchable` |
| `failed_unclear` | failed and the judge finished, but the diagnosis would wait |
| `excluded` | the judge excluded the session |
| `not_finished` | failed, but there is no diagnosis, no judge ran, or it returned an error or an invalid reply |

| Name | Holds |
| --- | --- |
| `agent_session_checks` | one row per check; rows are only added |
| `agent_checked_sessions` (view) | one row per session, with the result of the check that counts |

Count sessions in the view. This gives those since a deployment:

```sql
SELECT result, COUNT(*) AS sessions
FROM `my-project.agent_analytics.agent_checked_sessions`
WHERE session_time >= @deployed_at
GROUP BY result
```

**Read `not_finished` before you read zero failures as good news.** After a
judge outage every failed session is `not_finished`. Run the check again and
record it: the newer result replaces it, unless it saw less of the session.

- **You choose.** The store does not pick sessions or decide which ones
  failed. Leave out a session whose own check did not run.
- **Which check counts.** The one that saw the most of the session: the latest
  `session_time`, then the latest `checked_at`, then the later call, then the
  higher `check_id`, so two calls in the same instant have a fixed order too.
  `checked_at` defaults to the time of the call, so set it when you record an
  older check. The check that counts can be one that did not finish.
- **Which session.** The key and the row checks are those of
  `agent_issue_evidence`, so two users with one session ID are two sessions.
- **`session_time`.** The time of the session's last row, for every result. A
  failure's time is never later than that, so a session that failed after a
  deployment is also counted as checked after it. It is `NULL` when no row has
  a time. Such a session is on neither side of a date.
- **Versions.** `taxonomy_version` and `judge_id` come from the diagnosis, and
  `judge_status` from its judge. They are `NULL` when there is none.
  `sdk_version` is the installed release and stands for the built-in rules,
  which have no version of their own. `rules_version` is your name for your
  own check and `checks`.
- **Text.** No evidence, rationale, quote or error text is stored.
- **Table and view.** Each call creates them when they are missing and never
  changes them. Pass many sessions in one call rather than one at a time.

## Check whether a fix worked

A fix that is live is not yet a fix that works. "No new failures" can also mean
little traffic, or a check that didn't run. `check_issue` compares the checked
sessions before the deployment with those since:

```python
from bigquery_agent_analytics.issue_store import check_issue

found = check_issue(client, issue_id, "support-2026-03-02")
print(found.summary())
```

It needs the fix from `record_fix`, and for every session both
`record_checked_sessions` and, if it failed, `record_diagnoses`. Before the
first `record_checked_sessions` it raises `NotFound`. It returns the first
answer that applies:

| `answer` | When |
| --- | --- |
| `still_happening` | a session failed with the issue after the deployment, by the check that counts, or without a check that saw the failure |
| `not_enough_data` | one of the reasons below |
| `stopped` | none of them |

| In `reasons` | Meaning | What to do |
| --- | --- | --- |
| `no_baseline` | no session was checked before, or none had the issue | record older sessions and their missing diagnoses, or raise `baseline_days` |
| `too_few_sessions` | fewer than `sessions_needed` were checked since | wait, or check more sessions |
| `checks_not_finished` | a session that failed since is `not_finished` | run its check again and record it |
| `diagnoses_not_recorded` | a session is `failed_clear` since, and no `matchable` diagnosis belongs to the check that counts | record the diagnosis; if it was made by another judge, with other categories or from more of the session than the check, record a check with it too |
| `checks_changed` | a column in `changed` has more than one value | check the older sessions again with the new version |

In this made-up example, 5 of 100 sessions had the issue before the fix:

```text
not_enough_data (too_few_sessions)
Fix 'support-2026-03-02', deployed 2026-03-02T09:30:00+00:00
Before: 5 of 100 checked sessions (5.0%)
After: 0 of 40 checked sessions (0.0%); left out: 2 with an unclear cause
Sessions needed after the fix: 59
Stopped after a fix does not mean stopped by it.
```

- **How many are enough.** At 5%, 59 sessions in a row without the issue happen
  by chance less than 5% of the time if nothing changed. At 1% it takes 299. At
  20% it would take 14, but the minimum is 20. This says that you looked hard
  enough, not that the fix worked with a chance of 95%. The earlier rate is
  itself an estimate: after one failure in 20 sessions it is a rough one. It
  also assumes that sessions fail independently of each other.
- **Which sessions count.** Those of the issue's root agent, each once. The
  check that counts is the one with the latest `session_time` and, of those, the
  newest. So if two batches overlap and one saw only the start of a session, the
  other one counts, whichever finished last. A rate is made of sessions that
  `passed` or are `failed_clear`, so a clear failure with another issue counts
  as one without this issue. If a session is checked again and passes, or its
  new check does not finish, an older diagnosis no longer counts.
- **Which diagnosis belongs to a check.** The session's diagnosis is picked in
  the same way as its check. It belongs to the check if it has the same
  `judge_id` and `taxonomy_version` as the check, is for a failure no later than
  the last row that the check saw, and was itself made from the session up to
  that row or further. So when a session goes on, fails again and the new
  diagnosis is not stored, the older one does not stand in for it, also if it is
  recorded late. Only the time of the last row is compared. So two cases can't
  be seen: the same rows checked again with the same judge, and more rows with
  the same last time, when only the new diagnosis is missing. Record both again.
- **Tables from before `session_time`.** An `agent_issue_evidence` table made
  from `main` before this column existed needs it once, or reading and recording
  fail: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS session_time TIMESTAMP`. Its
  older rows have no value there. They still count in the list of issues, but
  belong to no check, so their sessions are in `undiagnosed_sessions` until you
  record the diagnoses again. Record all of them again, not only those of the
  issue that was fixed: otherwise the other failures stay out of the earlier
  rate, which comes out too high, and `sessions_needed` too low. Give each its
  original `diagnosed_at`: without it, an older diagnosis becomes the newest,
  and a session that passed a check since can count as a new failure. An older
  row that was diagnosed after its session's check counts as a failure without
  a check, unless that check is `failed_clear`. The views `agent_issues_summary` and
  `agent_checked_sessions` keep their old order until you drop them. They are
  made again with the next record.
- **What is left out.** Sessions that are `failed_unclear`, `not_finished` or
  `excluded`, or `failed_clear` without a stored diagnosis. They could have the
  issue or say nothing about it, so they are shown apart. Look at the unclear
  ones since the fix before you rely on `stopped`.
- **Failures without a check.** Sessions with a diagnosis but no check are in no
  rate, since nothing says how many clean ones there were beside them. The same
  goes for a failure later than the last row that the check saw, for one whose
  check has no `session_time`, and for one that the check did not find. That is
  when the check isn't `failed_clear` and the diagnosis saw more of the session,
  whichever ended last, or as much and was made later. An example is an unclear
  session that you look at again and record only the diagnosis of. One since the
  deployment still means `still_happening`.
- **Older failures without a diagnosis.** A session that was `failed_clear`
  before the deployment and has no diagnosis is not in the earlier rate. If
  such sessions failed for other reasons, the rate comes out too high and
  `sessions_needed` too low. If they had this issue, it is the other way round.
  When `undiagnosed_sessions` in `before` isn't 0, record those diagnoses
  before you rely on `stopped`.
- **Before or after.** A session with the issue counts by the time it failed, any
  other by its `session_time`. One without a time is in neither period. A
  `not_finished` check stays unfinished when only a failure from an earlier
  period than its session is diagnosed: a later one may still be missing. If
  the fix reached users step by step, take the time at which it had reached all
  of them as `deployed_at`: failures in the old version would count against it.
- **Several fixes.** `after` has no end, so a later fix is part of it. Check the
  later one by its own name.
- **Versions.** `rules_version`, `sdk_version`, `taxonomy_version` and
  `judge_id` are compared over all finished checks of both periods, also those
  of sessions that are in no rate because of a newer diagnosis. Name your
  own check in `rules_version`: a change that has no name can't be seen.
  `agent_version` is not compared, since a fix changes it.
- **What it sends.** Two queries that only read. The issue's status stays as it
  is.

## Close and reopen an issue from a check

`update_issue_from_check` records the answer on the issue: it closes one that
stopped, and reopens the same one if it fails again. First look at what it
would do:

```python
from bigquery_agent_analytics.issue_store import update_issue_from_check

found = update_issue_from_check(client, issue_id, "support-2026-03-02")
print(found.summary())  # this has written nothing

update_issue_from_check(client, issue_id, "support-2026-03-02", apply=True)
```

It runs `check_issue`, and with `apply=True` adds at most one event to
`agent_issue_events`:

| `action` | When | Event |
| --- | --- | --- |
| `close` | the issue is `open` or `in_progress`, and the answer is `stopped` | `resolved`, decided by `production_check`, with the `deployment` and, in `reason`, the numbers of the check |
| `close` | the issue is `resolved` and has a newer failure, but only from before this fix, and the answer is `stopped` | the same, so the issue stays `resolved`, now by this fix |
| `reopen` | the issue is `resolved` and has a newer failure, and the row above doesn't apply | `open` |
| `none` | `reason` says why | none |

| `reason` of `none` | Meaning |
| --- | --- |
| `not_stopped` | the answer is `still_happening` or `not_enough_data`; see `check` |
| `no_new_failure` | the issue is resolved, and nothing newer failed |
| `closed_before` | a check of this deployment closed the issue once, and it was opened again since |
| `not_an_issue` | a person said so, and that is never changed here |

- **What is a newer failure.** If a check closed the issue, one since the
  deployment of the fix that it checked, because it said that there was none.
  If a person did, one after `decided_at`: they may have known the earlier
  ones. The time at which the session failed counts, not when it was recorded,
  so an older failure that arrives late changes nothing. A session counts if
  its failure is confirmed and diagnosed as this issue, or is diagnosed as it
  and its check was not recorded. An unclear or excluded session, one whose
  check did not finish, and one without a diagnosis reopen nothing.
- **The answer is about the fix that you name.** The issue can reopen for a
  failure from before that fix, so `check.answer` can be `not_enough_data`.
  `summary()` then says since when the sessions are counted. If the answer is
  `stopped` and the fix is newer, it becomes the one that closed the issue:
  from then on only a failure since its deployment is a newer one, and
  `resolved_by` is `production_check`, also if a person had closed it.
  `reopened_count` doesn't count the failures in between. To have them counted,
  run this before the next fix is deployed.
- **One deployment closes an issue once.** If it was opened again since, by a
  failure or by a person, the same check doesn't overrule that. Record the next
  fix and check that one, or let a person decide.
- **A resolved issue still needs a fix here**, also one that a person closed:
  `deployment` names the check to run. Which failures are newer does not depend
  on it.
- **If someone decides at the same time.** The event is written only if the
  status is still the one that this call read before the check. Otherwise it
  raises `RuntimeError` and writes nothing, and you can repeat the call. Two
  such calls at the same moment can each store a row, and both count as one
  change.
- **How often a fix lasts.** `reopened_count` is how often an issue went from
  `resolved` back to `open` or `in_progress`, whoever reopened it.
  `resolved_by` tells the closed ones apart:

  ```sql
  SELECT resolved_by, COUNT(*) AS issues, COUNTIF(reopened_count > 0) AS came_back
  FROM `my-project.agent_analytics.agent_issues_summary`
  WHERE status = 'resolved'
  GROUP BY resolved_by
  ```

  This covers the issues that are closed now. One that is open again is not in
  it, and `resolved_by` is who closed the issue last, not whose closing failed.
  `agent_issue_events` has every change.

- **What it does not do.** It runs when you call it, for one issue. It sends no
  alert, and closes nothing in another tracker.
- **What it sends.** A preview sends three queries that only read, and a fourth
  for a resolved issue. `apply=True` then creates the tables if needed and adds
  the event, as `set_issue_status` does, but only if the status is still the
  one that was read.

## Compare issues before and after a fix

A fix can solve one problem and feed another. `issues_after_fix` compares
every issue of the agent before and after the deployment that you recorded
with `record_fix`. It writes nothing.

**Record both the check and the diagnosis of a failed session**, with
`record_checked_sessions` and `record_diagnoses`. With the check alone, the
session is checked but affects no issue. With the diagnosis alone, it is not
counted. If you diagnose a session again, record both again. These are two
writes, and a comparison that runs between them mixes the new record with the
old one, so run it after both.

In this made-up example, 50 sessions were checked in the week before the
deployment and 100 in the week after:

```python
from bigquery_agent_analytics.issue_store import issues_after_fix

result = issues_after_fix(client, issue_id, "support-2026-03-02")
print(result.summary())
```

```text
Issues after the fix in 'support-2026-03-02'
Before: from 2026-02-23T09:30:00+00:00 until before 2026-03-02T09:30:00+00:00, 50 checked (0 failed without a matching issue), 2 unclear, 0 excluded, 0 not finished
After: from 2026-03-02T09:30:00+00:00 until before 2026-03-09T09:30:00+00:00, 100 checked (0 failed without a matching issue), 3 unclear, 0 excluded, 0 not finished
fixed: Fetch gives up: 10 of 50 (20.0%) -> 0 of 100 (0.0%), -20.00 points
worse: Search finds nothing: 1 of 50 (2.0%) -> 6 of 100 (6.0%), +4.00 points
not_worse: Order tool times out: 2 of 50 (4.0%) -> 4 of 100 (4.0%), +0.00 points
After the fix does not mean because of it. Traffic may have changed too.
```

The affected sessions fell from 13 to 10, and still one issue grew.

| Mark | The first that applies |
| --- | --- |
| `not_enough_data` | fewer than 20 checked sessions in either period (`min_sessions`) |
| `new` | it affects sessions after the deployment, and none of its known sessions ended before it |
| `worse` | its rate rose by at least one percentage point (`min_increase`) |
| `not_worse` | everything else |

The two limits are starting values and have not been tested on real traffic.
With 20 sessions, a single one is five points. The fixed issue never gets a
mark, but its line says when a period has fewer than `min_sessions` checked
sessions.

- **Periods.** Seven days on each side (`window_days`). If less time has
  passed since the deployment, both periods are that short.
- **Which side.** `session_time` decides, for every count. A session that
  failed before the deployment and ended after it counts as after, so a fixed
  issue can look as if it still happened. This matters most soon after a
  deployment, when both periods are short. `prior_failure_sessions` has the
  number of these sessions for each issue, and the text shows it when there
  are any. They stay in the rate and don't change the mark.
- **When it failed.** The time of the step that the session's diagnosis
  blames, or of the run's last row if it blames none. The second can be later
  than the failure itself, so the number can be too low.
- **Rates.** Out of the sessions whose check that counts is `passed` or
  `failed_clear`. All others are in no rate. The numbers of `failed_unclear`,
  `excluded` and `not_finished` are shown for each period. A new kind of failure
  often shows up as unclear first. Many unfinished checks can make every rate
  look better than it is.
- **What `new` can miss.** Only one diagnosis of a session counts. If a
  session failed before the deployment, went on and was diagnosed again after
  it, the earlier failure is not counted, so an old issue can be marked `new`.
  The same happens if the earlier failures were never recorded, or if the
  check that counts for those sessions is not `failed_clear`.
- **Diagnoses without a check.** They are in no count, but they can stop an
  issue from being `new`. There is no check to take a `session_time` from, so
  the failure time decides whether the session is an earlier one.
- **Which issues.** All issues of the same root agent, also those marked
  `not_an_issue`. A clear failure that is in none of them is in the checked
  sessions but in no issue's line. `unmatched_sessions` gives their number for
  each period. It includes sessions whose diagnosis was not recorded or is no
  longer `matchable`.
- **Order.** The fixed issue first, then the largest increase. Equal changes
  are sorted by issue ID.
- **Periods that can't be compared.** If `rules_version`, `judge_id`,
  `taxonomy_version` or `sdk_version` is not the same for all finished checks
  of both periods, the result names it in `changed_versions` and gives no
  marks. The versions are those of the recorded checks, excluded sessions
  included, and of the diagnosis of each clear failure. An unnamed
  `rules_version` or `sdk_version` differs from a named one. To compare anyway,
  check and diagnose the sessions of both periods again with one setup.

## Rank issues by business result

The failure that happens most often is not always the one that matters most.
If you know what became of your sessions, for example which ones lost an
order, `rank_issues_by_outcome` puts the issues in that order. It sends one
query and writes nothing.

You provide a table or view with one row per known result:

| Column | Type | Meaning |
| --- | --- | --- |
| `session_id`, `user_id`, `root_agent_name` | `STRING` | the session, as in `agent_issue_evidence` |
| `outcome` | `STRING` | for example `order_lost` or `ticket_reopened` |
| `happened` | `BOOL` | `FALSE` means someone checked and it didn't happen |
| `occurred_at` | `TIMESTAMP` | when it happened, if it did |
| `outcome_id` | `STRING` | your own ID, such as the order number; may be null |
| `basis` | `STRING` | `observed` or `projected` |

**A session without a row is unknown.** It is not counted as "didn't happen".

In this made-up example, seven sessions failed in March:

| `session_id` | `user_id` | Issue |
| --- | --- | --- |
| s1 | ana | Search finds nothing |
| s2 | ben | Search finds nothing |
| s3 | cleo | Search finds nothing |
| s4 | dev | Search finds nothing |
| s5 | eli | Order tool times out |
| s6 | fay | Order tool times out |
| s7 | gus | Fetch gives up |

The shop knows this about them. All rows have the root agent `support` and
the outcome `order_lost`:

| `session_id` | `user_id` | `happened` | `outcome_id` | `basis` |
| --- | --- | --- | --- | --- |
| s1 | ana | false | order-11 | observed |
| s2 | ben | false | order-12 | observed |
| s3 | cleo | true | order-13 | projected |
| s5 | eli | true | order-14 | observed |
| s5 | eli | true | order-14 | observed |
| s5 | eli | true | order-15 | observed |
| s6 | fay | true | order-16 | observed |

```python
from datetime import datetime, timezone

from bigquery_agent_analytics.issue_store import rank_issues_by_outcome

ranking = rank_issues_by_outcome(
    client,
    "session_outcomes",
    "order_lost",
    start=datetime(2026, 3, 1, tzinfo=timezone.utc),
    end=datetime(2026, 4, 1, tzinfo=timezone.utc),
)
print(ranking.summary())
```

```text
Issues seen with 'order_lost', by sessions
Failed from 2026-03-01T00:00:00+00:00 until before 2026-04-01T00:00:00+00:00
1. Order tool times out: observed 2 of 2 known (2 affected), projected no data
2. Search finds nothing: observed 0 of 2 known (4 affected), projected 1
- Fetch gives up: observed no data (1 affected), projected no data
Rows left out: 0 rejected, 0 unclear
Seen with an issue does not mean caused by it.
```

The issue with the most sessions comes second. Session s5 lost two orders,
one of them listed twice, and counts as one session. `ranking.issues` holds
the same figures with the issue IDs.

- **Seen with, not caused by.** An order can be lost in a session for another
  reason than its failure. The ranking does not compare with sessions that
  don't have the issue either.
- **Order.** By sessions with an observed outcome, then by issue ID. Issues
  with no data come last. Projected results never change the order. A session
  can be in both columns, so don't add them up.
- **Known.** Sessions with an observed row, true or false. A true one counts
  even if another row of the session says false. If an unclear row says it
  happened, a false row does not make the session known: 0 is never shown for
  a loss that only could not be placed. Compare known with affected
  before you trust a position: an issue can be low because few of its sessions
  were followed up.
- **Period.** `start` is included, `end` is not, and both apply to the time of
  the failure. Outcomes of those sessions count whenever they happened, so
  `occurred_at` is not used. A ticket reopened next week changes this week's
  ranking, so run it again later. Issues without a failure in the period are
  not listed.
- **Issues.** A session belongs to the issue of the diagnosis that counts, as in
  `agent_issues_summary`, so it counts for one issue at most. The status plays
  no part: issues marked `not_an_issue` are ranked too.
- **Rejected rows.** `basis` is anything but `observed` or `projected`, or
  `happened` is null.
- **Unclear rows.** The row fits several diagnosed sessions, such as two
  experiments with one session ID, or has a null user or root agent that the
  diagnosed session has. The same goes for an `outcome_id` that happened in
  several sessions on the same basis: it is one lost order, and nothing says
  whose. Such rows count for no session. An issue that they fit shows their
  number at the end of its line. A row that fits sessions of two issues is
  shown for both, and once in the total.
- **Copies of one row.** Sessions are told apart by `session_id`, `user_id`
  and `root_agent_name` as you give them. A second copy of a true row with the
  same `outcome_id`, but without one of these, counts as another session and
  makes both copies unclear. Leave incomplete copies out of your table.
- **Upper and lower case** always differ, in `basis`, IDs and names, also when
  a column or dataset has the collation `und:ci`.
- **Types.** The text columns must be `STRING`. If your view has no order
  number, write `CAST(NULL AS STRING) AS outcome_id`; cast a numeric one too.
- **What is not reported.** Both numbers cover only rows that fit a session of
  the ranking. Rows of other sessions, such as clean ones, are ignored. A
  second run of a session is noticed only if it was diagnosed too.
- **Other datasets.** `outcomes_table` can also be `dataset.table` or
  `project.dataset.table`, in the same location as the issue tables.
