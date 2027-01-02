# Changelog

All notable changes to `bigquery-agent-analytics` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Close an issue on production evidence, and reopen it if it comes back (#1010)** —
  `issue_store.update_issue_from_check()` runs `check_issue()` and says what it
  would do. With `apply=True` it marks an issue that stopped as `resolved`, with
  the deployment and the numbers of the check, or reopens the same issue after a
  newer failure. It never changes an issue that is `not_an_issue`, and one
  deployment closes an issue only once. `agent_issues_summary` and
  `list_issues()` gain `resolved_by` and `reopened_count`. A view that already
  exists is not changed: drop it to get the columns. See
  `docs/failure_diagnosis.md`.

- **Check whether a fixed issue has stopped in production (#1006)** —
  `issue_store.check_issue()` compares the checked sessions before a deployment
  with those since, and answers `still_happening`, `not_enough_data` or
  `stopped`. It shows both rates, how many sessions are needed at the earlier
  rate, and the sessions that say nothing certain. An unfinished check, a
  diagnosis that was not recorded or a changed judge never counts as good news.
  It only reads. See `docs/failure_diagnosis.md`.
  An `agent_issue_evidence` table made from `main` before this needs a new
  column once: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS session_time TIMESTAMP`.
  Its older rows belong to no check until their diagnoses are recorded again.
  Existing `agent_issues_summary` and `agent_checked_sessions` views keep their
  old order until you drop them. The next record makes them again.

- **Every other issue before and after a fix (#1007)** —
  `issue_store.issues_after_fix()` compares the share of checked sessions that
  each issue of an agent affects in two equal periods around a deployment. The
  fixed issue comes first, and the others are marked `new`, `worse`,
  `not_worse` or `not_enough_data`. If the check itself changed, the result
  says that the periods can't be compared. It only reads. See
  `docs/failure_diagnosis.md`.

- **Status, "not an issue" and the shipped fix on each issue (#1003)** —
  `issue_store.set_issue_status()` marks an issue `open`, `in_progress`,
  `resolved` or `not_an_issue`, with a reason. `record_fix()` links the change
  that fixed it, with the time it reached production and a name for that
  deployment. Both only add rows to the new table `agent_issue_events`.
  `agent_issues_summary` gains a `status` column and keeps every issue, while
  `list_issues()` leaves out `not_an_issue` unless asked. A view that already
  exists is not changed: drop it to get the column. See
  `docs/failure_diagnosis.md`.

- **Rank issues by business result (#1009)** —
  `issue_store.rank_issues_by_outcome()` joins the issues to your own table of
  session outcomes, such as lost orders, and ranks them by the sessions in
  which the outcome was observed. Projected outcomes have their own column and
  never change the order. A session without a row is unknown, and an issue
  without a known outcome shows "no data", not 0. Rows with a bad `basis`, or
  that could belong to more than one session, are left out and counted, the
  latter per issue too. A session with such a loss is unknown, never "did not
  happen". An outcome is "seen with" an issue, not caused by it. See
  `docs/failure_diagnosis.md`.

- **A record of every checked session, clean ones included (#1004)** —
  `issue_store.record_checked_sessions()` appends one row per checked session
  to `agent_session_checks`: `passed`, `failed_clear`, `failed_unclear`,
  `excluded` or `not_finished`, with the time of the session and the versions
  of the check. The view `agent_checked_sessions` counts each session once, by
  the check that saw the most of it and, of those, the newest, so running the
  check again after a judge outage repairs
  the record. A failed session without a finished judge is `not_finished`,
  never `passed`. See `docs/failure_diagnosis.md`.

- **Recurring failures under issue IDs that don't change (#1002)** — the new
  `issue_store` module keeps `SessionDiagnosis` results in BigQuery.
  `record_diagnoses()` appends them to `agent_issue_evidence`,
  `create_issue()` stores an issue in `agent_issues`, and the view
  `agent_issues_summary` shows its first seen, last seen and number of
  sessions. Issues and failures match on root agent, failure category, rule
  ID and tool, which is a shared symptom and not a proven cause. A diagnosis
  that can't match is kept as waiting, or as excluded when the judge excluded
  the session, with the reason. Evidence text is left out when
  `diagnose_failed_session()` was given a reference answer or private
  context, which the new `SessionDiagnosis.context_applied` records, or when
  the caller passes `context_applied=True`. See `docs/failure_diagnosis.md`.

- **Compare two groupings of the same sessions (#1011)** —
  `scripts/compare_groups.py` takes two CSV files, for example a person's
  groups and the SDK's issues, and prints pairwise precision and recall, the
  pair counts behind them and the share of sessions in a group. Sessions are
  matched by `identity_key`. It needs no BigQuery access and calls no model.
  `scripts/README.md` has the file format and a query that exports the SDK's
  groups.

- **Retained-history error lookup (#1018, #1029, #1037, #1038)** —
  `Client.error_history()` finds an exact error-message substring, optionally
  for one tool, with full session identity and dry-run cost guardrails. A
  missing configured source table or its dataset returns `query_failed`; the
  summary and error name the table and location and direct callers to
  matching `table_id=` and `location=` arguments.

- **`gm import-dataplex-glossary` entry links (#612)** — opt-in
  `--include-links` imports a glossary's `synonym` and `related` entry
  links and `--include-definitions` its `definition` links, with one
  `LookupEntryLinks` lookup per term in each location searched. A lookup
  finds only the links stored in its location (a definition link is
  stored in its data asset's location), so the repeatable
  `--link-location` lists the locations to search, by default the
  glossary's own (a `global` glossary whose terms define BigQuery tables
  in `us` needs `--link-location global --link-location us`), and the
  summary lists the locations searched. A synonym between two terms of
  the glossary adds each term's display name to the other's
  `skos:altLabel` and one abstract `skos_exactMatch` relationship, and a
  related link one abstract `skos_related` relationship; a link to
  anything else, such as a term of another glossary, is kept on the term
  as `skos:exactMatch` or `skos:relatedMatch`, and a definition keeps its
  data asset (with `#<path>` for a column) in `dataplex:defined_assets`.
  A link whose other end the caller may not read, which the service
  masks as `*`, is not imported: it is listed in
  `dataplex:redacted_entry_links` and counted in the summary. A link type
  is read the same whether the service gives the project of the system
  link types as `dataplex-types` or as its number.
  `--max-links-per-term` (default 100) caps the links read per term in
  each location, in pages of at most 10, and a term with more fails the
  import (`import-api-error`) instead of producing a partial ontology, as
  does a lookup that returns the same page token twice. Without either
  flag no lookup is made and the output is unchanged. From Python,
  `import_dataplex_glossary()` takes `include_links=`,
  `include_definitions=`, `max_links_per_term=`, `link_locations=` and
  `catalog_client=`, and `map_dataplex_glossary()` takes the fetched
  links as `entry_links=` (and the locations searched, for the summary,
  as `link_locations=`). The `[dataplex]` extra now requires
  `google-cloud-dataplex>=2.17.0`, the first release with
  `CatalogServiceClient.lookup_entry_links`; a glossary without its entry
  links still imports with 2.12.0 or later.

### Changed

- **`materialize-window` and `ontology-build` write the graph tables
  together** — each table waited for every step of the one before it: a
  staging load, delete and insert in `materialize-window`, and a delete and
  streaming insert in `ontology-build`, which also creates the tables this
  way. Up to eight tables now run at a time. The jobs, their order on each
  table and the results are the same. If the client's HTTP session can't be
  set up, for example because its certificate is missing, the error is now
  raised before any table is written. Before, only the first request failed
  and the rest were sent without the certificate.

- **`Client.insights` waits less for the Gemini API** — the seven analysis
  prompts ran one after another, and so did the per-session calls when
  BigQuery can't extract the facets. They now run up to five at a time, like
  the other Gemini API fallbacks. The prompts, the report and its order are
  the same.

- **Vector-search numeric arguments are validated strictly (#898)** —
  `search(since_days=0)`, which previously omitted the recency filter, now
  raises `ValueError`, as do float or string values for `top_k` and
  `since_days`. All-zero query embeddings and embeddings with non-real
  elements such as strings, booleans, and Decimal values are also rejected
  before querying.
- **The Grafana efficiency trial is now the main dashboard (#661)** —
  `dashboards/grafana/bqaa-dashboard.json` takes the trial's panels and
  queries and keeps its `bqaa-dashboard` uid and *BigQuery Agent Analytics*
  title; `bqaa-dashboard-efficiency-trial.json` is removed. Filters are
  interpolated as JSON arrays and the dropdowns leave out blank values;
  token sums fall back to `attributes.usage_metadata`, under the direct
  logger's and the Gemini API's key names; the LLM calls query also returns
  the estimated cost and total tokens, so `queries/estimated_cost.sql` is
  gone; and **Trace detail** adds `trace_id` and `otel_trace_id`. The trial's
  panel changes come along: a session link opens **Trace detail** in a new
  tab, **Errors over time** draws bars, and table columns can shrink to
  80 px. The Streamlit dashboard's token sums and **Tool errors** / **Trace
  detail** columns follow the same queries. The gallery export is now
  `gallery/bqaa-dashboard.gallery.json`, and
  `tests/test_grafana_efficiency_trial.py` is now
  `tests/test_grafana_dashboard.py`.

### Fixed

- **Session memory counts a streamed model call once** — with streaming on, ADK
  logs one `LLM_RESPONSE` per chunk on the call's span, and
  `BigQuerySessionMemory.get_recent_context()` (and
  `BigQueryMemoryService.get_session_context()`) applied `LIMIT @max_events` to
  every chunk, crowding out the session's user message and earlier sessions.
  The query now collapses `LLM_RESPONSE` rows per `(session_id, trace_id,
  span_id)` before `LIMIT`, keeping the newest row with text (breaking equal
  timestamps by text length). Rows without a `trace_id` or `span_id` still
  count separately. Callers now also need read access to the `trace_id` and
  `span_id` columns.
- **The batch LLM judge's feedback keeps non-ASCII text and explains a score
  under the criterion's name (#1201)** — on the `ML.GENERATE_TEXT` path, a
  list or object justification and a rejected score value were written as
  JSON with `\u` escapes, so text in another language was hard to read and
  a long rejected value could be cut in the middle of an escape. Both now
  keep the characters as written, and the rejected value is cut at 40
  characters. When a criterion has a custom `score_key` and the reply puts a
  number outside 0-10 under the criterion's own name instead, such as
  `{"correctness": 11}`, the feedback now gives the same "Invalid judge score"
  reason. Only numbers get it, since that fallback doesn't read strings.
  Scores and pass results are unchanged.
- **`ontology-build` exits 1 when a table was not written** — it ignored failed
  inserts and exited 0, although the old rows of the sessions could already be
  deleted. It now names each such table and the reason on stderr, also with
  `--skip-property-graph`. The output and the result of
  `build_ontology_graph()` gain `table_statuses`. A DELETE that fails while the
  rows are still in the streaming buffer doesn't change the exit code.
- **`binding-validate` reports a missing table as `missing_table`** — the error
  text of the BigQuery client contains the request URL, which always has the
  word `datasets` in it, so every missing table was reported as
  `missing_dataset`. Only a missing dataset or project gets that code now. A 401
  or 403 is always `insufficient_permissions`, also when its text says that the
  table may not exist. `validate_binding_against_bigquery()` and
  `ontology-build --validate-binding` change the same way, and so does the
  failure text of `bqaa-materialize-window`.
- **`FIN-SEEN-NOT-REPORTED` no longer fires on an answer that has the value
  (#600)** — a session whose tool printed `mean = 812.45` and whose answer was
  "The mean is 812.45 mm at 3 stations" was labeled as if the agent had never
  reported the mean. The rule now looks for the reference value anywhere in the
  final response: a number, a string, or every item of a list.
  `FIN-IN-ANSWER` still needs the answer to state the value as its result, so
  such a session may have no `finalization` label.
- **The rules no longer read a failed tool's diagnostic as its output (#600)** —
  a request that failed with `HTTP 404` gave `FIN-SEEN-NOT-REPORTED` for the
  reference `404`. A failed tool's result now counts as output only when its
  error is logged apart from it and doesn't have the value itself.
  `ToolStep.result` is empty for a `TOOL_ERROR` row without a result, so read
  `ToolStep.error_message` in `checks`, and a dossier shows the message once.
  This changes the `digest` of the dossier of such a session.
- **`FIN-IN-ANSWER` skips more counts that only look like the answer (#600)** —
  for the reference `3`, `812.6, computed over 3 files` was already skipped. An
  article or `all`, `these` or `those` before the count, bold around it, and an
  `n=` in parentheses after another number are now skipped too, as in
  `812.6 from the 3 files`, `over **3** files` and `812.6 (sample size n=3)`.
- **The rules tell better whether a run completed, and what stopped it (#600)** —
  an invocation that was resumed still counted as completed from its first
  attempt's `INVOCATION_COMPLETED`, which hid the error that stopped it. Only
  rows since the last `INVOCATION_STARTING` count now, also for the LLM call
  limit, whose row is the new `SessionFacts.call_limit_row`. Without an
  `INVOCATION_COMPLETED` or `INVOCATION_ERROR` row, a sub-agent's
  `AGENT_COMPLETED` no longer completes the run while the agent above it is
  still open, except after `transfer_to_agent`. A last tool result that matches
  `ToolProfile.tool_error_pattern` now gives `TB-ABORT` in a run that stopped
  there, as a `TOOL_ERROR` row does, and a dossier shows that result under
  Outcome. Rows logged at one time are read in the order an attempt logs them,
  not by event type: starts, work, errors, ends.
- **`label_failed_session_rules()` keeps the other labels when one has no
  `span_id` (#600)** — one rule or check whose anchor row had no `span_id`
  raised `ValueError`, and every other label was lost. Only that rule or check
  now gives no label. The error is still raised when no label is left.
- **Calls with unknown arguments no longer count as exact repeats (#600)** —
  calls whose arguments were not logged or were `[REDACTED]` all looked the
  same, so seven different ones could give `TW-THRASH`. A call now counts as an
  exact repeat only when its `TOOL_STARTING` row shows the tool and every
  argument. Repeated calls with the same logged arguments, or with
  `"args": {}`, still count. `IE-PREVIEW-ONLY` needs the name of every tool the
  session called.
- **One purpose for several files no longer counts as thrash (#600)** — calls
  with like purposes counted as near-duplicates whatever they did, so "preview
  the data file" on nine files gave `TW-THRASH`. Purposes are now compared only
  between calls with the same `ToolProfile.path_arg` value or, when neither
  call has one, the same tool.
- **`ToolProfile` patterns no longer search all of a long result (#600)** —
  `tool_error_pattern` and `failed_call_pattern` were searched in the whole
  result, where a pattern such as `.*failed` takes minutes on a 500 KB line.
  Of more than 9,000 characters they now see the first and the last 4,000, or
  a few hundred more, so a match in the middle is missed. A bytes pattern
  raises `TypeError` when the profile is made, not at the first search.
- **`materialize-window` and `ontology-build` no longer add a session's rows
  again when BigQuery denies the DELETE** — the "Access Denied" message ends in
  "or perhaps it does not exist", so the table was taken for a missing one and
  the insert went ahead next to the old rows. The table now fails with the
  access error as its `insert_error`, so `materialize-window` reports
  `materialization_failed` and keeps the checkpoint. A streaming write also
  stops when its DELETE can't get a client.
- **`materialize-window` reports `skipped` only when the table is missing** —
  any "not found" error, such as a missing job or a dataset in another
  location, used to count. Those are now `delete_failed` and not `idempotent`,
  and so is a batch load that fails before its DELETE.
- **`AnomalyDetector` counts a streamed model call once in hourly latency** —
  with streaming on, ADK logs one `LLM_RESPONSE` per chunk, each with the
  latency so far, and the hourly averages behind `detect_latency_anomalies()`,
  `forecast_latency()` and `train_latency_model()` averaged them all. Turning
  streaming on looked like a drop in latency. Such a call now counts once, with
  its highest latency, in the hour it finishes, so the averages usually go up
  for streamed calls. Retrain a legacy model that was trained on them. Rows
  without a `trace_id` or `span_id` still count separately.
- **The code evaluators count a streamed model call once** — with streaming on,
  ADK logs one `LLM_RESPONSE` per chunk, each with the token counts and latency
  so far, and `SESSION_SUMMARY_QUERY` added them all up. `token_efficiency` and
  `cost_per_session` now use the call's highest counts, so they go down for
  streamed sessions, and `latency` and `ttft` no longer average the chunks.
  The `total_events` that custom metrics read counts such a call's responses
  once. Rows without a `trace_id` or `span_id` still count separately.
- **Session memory no longer answers a message with an earlier response** —
  when the last user message of a past session had no response,
  `BigQuerySessionMemory.get_recent_context()` paired it with the response to
  an earlier message. `agent_response` is now `None` for that episode.
- **`cost_per_session()` no longer reads a missing token count as $0 (#1014)** —
  a session whose model calls had no token counts got an estimated cost of $0,
  passed, and looked like the cheapest one. Its observed cost is now `None`.
  The metric details have a `cost_state` (`estimated`, `missing_token_counts`,
  `no_model_calls` or `invalid_telemetry`). For `missing_token_counts` they also
  name the missing counts and give the known part of the cost as
  `known_cost_usd`. Such a session still fails when the known part is over the
  budget and otherwise passes, unless the new `fail_on_missing_telemetry=True`
  is set. `bq-agent-sdk evaluate` prints the state, and the known cost if there
  is one, on its failure lines. Negative token counts, which passed before, now
  fail. So does a negative, boolean or non-finite `llm_calls`, which was not
  read before.
- **Skill evolution defaults to `gemini-3.8-flash` (#769)** —
  `scripts/skill_evolution.py` defaulted to the retired `gemini-2.5-pro` in its
  function and its CLI. Both now use the deployed job's default. Standard
  pay-as-you-go serves it from `global`, `us` and `eu`, so change a
  `GOOGLE_CLOUD_LOCATION` of `us-central1` or pass `--location`. Explicit models
  work as before.
- **`SystemEvaluator` fails a session on a score it can't trust (#961)** — a
  custom metric that returned `NaN` or `inf` was scored 1.0 and passed, `True`
  and a numeric string such as `"0.9"` were read as scores, and `-inf` or
  `False` passed at `threshold=0.0`. A score that is a boolean, a string,
  `NaN` or infinite is now 0.0 and fails at any threshold. The pre-built
  gates fail a boolean or `-inf` observation instead of passing it.
  `context_cache_hit_rate` fails a session when a count it reads
  (`input_tokens`, `cached_tokens` or `cache_telemetry_events`) is a boolean,
  `NaN`, infinite or too large for a float, or when the ratio overflows;
  several of these used to pass. Telemetry is still missing, not corrupt,
  when `cache_telemetry_events` is `0` or `None`, or when it is absent and
  `cached_tokens` is absent or `None` too; a summary that has a
  `cached_tokens` value but no `cache_telemetry_events` key is still read as
  having telemetry. `aggregate_scores` leaves non-finite scores out of an
  average, where one `NaN` made the whole average `NaN`, and omits a metric
  that has no finite score.
- **`SystemEvaluator` checks thresholds and budgets when built (#961)** —
  these were accepted and now raise `ValueError`, so `bq-agent-sdk evaluate`
  exits 2 before any query: an `add_metric()` `threshold` outside `[0, 1]`,
  or one that is a boolean or a string, and a `budget` that is not a finite
  number; an `error_rate(max_error_rate=...)` outside `[0, 1]`, so
  `--evaluator=error_rate --threshold=5` is rejected; a negative or
  non-finite budget for `latency`, `ttft` or `cost_per_session`, or
  `input_cost_per_1k` or `output_cost_per_1k` rate for `cost_per_session`;
  and a `turn_count(max_turns=...)` or `token_efficiency(max_tokens=...)`
  that is not a non-negative integer. That includes an integral float such as
  `10.0` passed from Python; for these two the CLI still converts
  `--threshold` to an integer.
- **`report.dataset` names the table a `SystemEvaluator` read (#961)** —
  `Client.evaluate(dataset="staging_events", evaluator=...)` with a
  `SystemEvaluator` read `staging_events` but labelled the report with the
  client's default table. `report.dataset` now names the table that was read.
- **Hardened LangSmith export latency, scalar, JSON, and config handling (#1030)** —
  `_map_row()` now ignores negative, non-finite, and overflowing `latency_ms`
  values (leaving `end_time` unset) instead of aborting exports with
  `OverflowError`, dropping valid rows on `NaN`, or emitting `end_time <
  start_time`. `_required_string()` and `_optional_string()` reject booleans and
  non-finite `float`/`Decimal` scalars (including `Decimal("sNaN")`), preventing
  malformed IDs from exporting as `"True"`/`"nan"` and preventing `NaN`
  `error_message` or `parent_span_id` cells from marking healthy runs as errored
  or corrupting parent links. `_row_watermark()` aligns missing/`None` (`""`),
  `bool` (`"true"`/`"false"`), and non-finite `float`/`Decimal` (`"nan"`,
  `"inf"`, `"-inf"`) cursor components with BigQuery
  `COALESCE(CAST(... AS STRING), '')` output (finite floats and decimals keep
  Python `str()`, and unsupported cursor types such as `BYTES`, `date`, or
  `time` continue falling back to `""`), and saved watermarks stay monotonic so
  skipped rows are not re-read or cause replays. `_path_value()` catches
  `RecursionError`, `_load_watermark()` translates `RecursionError` to
  `ValueError` and rejects boolean `version` values, and `_json_compatible()`
  plus batch retry payload cloning run iteratively, encoding non-finite floats
  in JSON payloads as strings (`"NaN"`, `"Infinity"`, `"-Infinity"`) and
  skipping rows whose decoded payloads are nested deeper than 200 container
  levels to avoid `RecursionError` in Python or downstream serializers. Non-UTC
  timestamps near `datetime.min`/`datetime.max` that overflow
  `.astimezone(timezone.utc)` return `None` in `_as_datetime()`, raise
  `ValueError` in `ExportConfig`, and exit with a CLI parameter error.
  `ExportConfig` now rejects boolean and non-integral integer limits, rejects
  boolean/non-finite `requests_per_second` (also validated via CLI) and
  `retry_backoff_seconds` (Python-API-only), storing both as validated `float`
  values, rejects non-`datetime` `since`/`until` values such as ISO strings and `date`
  objects, and normalizes naive/aware `since`/`until` datetimes to UTC before
  comparison.
- **A fence inside a multiline string no longer cuts a fenced JSON reply
  short (#1201)** — in a reply that starts with a fence, such as
  ```` ```json\n[{"score": 9}, {"note": "a\n```py\nx\n```\nb"}]\n``` ````,
  `strip_markdown_fences` reads strings only within a line, so it took the
  fence inside the note for the closing one and the array looked cut off.
  `_parse_json_from_text` now reads such a reply again with strings running
  across lines, and uses that reading only when it is one complete JSON
  value, so the reply gives what the same JSON gives without the fences.
  A reply cut off inside a string still returns `None`.
- **The batch LLM judge says why a session was left unscored (#1201)** — On
  the `ML.GENERATE_TEXT` path, a score outside 0-10 or one that isn't a number
  now gives the feedback "Invalid judge score for <criterion>: expected a
  number from 0 to 10, got <value>.", the Gemini API judge's message plus the
  value, followed by the judge's justification. Before, the feedback held only
  the justification, often empty. A justification that is a list or an object
  is written as JSON instead of a Python repr. After the replies for every
  criterion are merged, a session left without a score for some criteria lists
  them in `SessionScore.details["unscored_criteria"]`, on the `AI.GENERATE`
  path too, and the debug log names them. A reply that isn't a JSON object,
  including a list around a score object such as `[{"correctness": 9}]`, is
  still left unscored, as the Gemini API judge leaves it, with the reply as the
  feedback. Scores and pass results are unchanged.
- **The `--exit-code` FAIL lines name an unscored judge criterion (#1201)** —
  When an LLM judge's reply has no readable score for a criterion,
  `bq-agent-sdk evaluate --evaluator=llm-judge --exit-code` and
  `evalbench-score --exit-code` now print
  `FAIL session=... metric=<criterion> unscored threshold=...` for it, with
  the feedback snippet. Before, such a session got only
  `FAIL session=...` with its feedback or `(no per-metric detail available)`,
  which looked like a session with no detail rather than a judge reply with no
  score, and a criterion missing next to a scored one wasn't named at all.
  Sessions whose evaluation raised keep the old line. A scored judge
  criterion is now checked against its own threshold, so one that passed no
  longer gets a FAIL line next to the criterion that failed, and a failing
  one shows `threshold=...`.
- **Span summaries read non-string answers (#631, #1304, #1307)** —
  `Span.summary` raised a `TypeError` for content such as `{"response": 0.93}`
  and returned a list or object as it was. It now shows both as text, and skips
  NaN, `pd.NA`, or a plain NumPy array of length 0 so that the next field is
  used.
- **Structured answers with infinity or NaN are written as valid JSON (#631)**
  — When the SDK writes a dict or list answer as text for `final_response`, a
  bare `Infinity`, `-Infinity` or `NaN` is now `"Infinity"`, `"-Infinity"` or
  `null`, because strict JSON readers reject the bare constants. The same goes
  for `replay_session()` when the whole content of an `LLM_RESPONSE` row is a
  list. Loaded content keeps its numbers. When `final_response` picks a row's
  `text_summary`, it still returns that text as it is.
- **A cut-off JSON array is caught when a string in it has a raw newline
  (#1229 follow-up)** — a judge reply such as
  `[{"score": 9}, {"note": "line one` followed by a raw line break and more
  text, then cut off, was still read as its first object, because strict JSON
  rejects the raw newline and decoding stopped there instead of at the cut.
  `_parse_json_from_text` now reads through raw control characters when
  checking whether an array was cut off, so these replies return `None` too.
  A complete array with a raw newline is read as before, unless reading
  through it reaches an integer past Python's digit limit or nesting too
  deep to decode, which now returns `None` too. A fenced reply after prose
  also no longer decodes each failed bracket twice.
- **`Client.evaluate` reads the most recent sessions (#55)** — with more
  sessions than `limit` (100 by default), the `SystemEvaluator` query and the
  `AI.GENERATE` and `ML.GENERATE_TEXT` judge queries had a `LIMIT` without an
  `ORDER BY`, so BigQuery was free to return any of them. Two runs over the
  same data could score different sessions, and a judge with several criteria,
  which runs one query per criterion, could miss a criterion for a session and
  fail it. All three now take the newest sessions first, with `session_id` as
  the tiebreaker, as `list_traces` and `evaluate_categorical` do.
- **Drift detection, question grouping and `BatchEvaluator` read the most
  recent rows** — `Client.drift_detection`, the semantic grouping in
  `Client.deep_analysis` and `BatchEvaluator.evaluate_recent_sessions` also had
  a `LIMIT` without an `ORDER BY`, so BigQuery was free to return any of the
  matching questions or sessions. They now take the newest first, with
  `session_id` as the tiebreaker, and then the question text in the queries
  that read questions. The `AI.EMBED` drift query picks those
  questions in a subquery and embeds only them. `BigFramesEvaluator` and
  `Client.insights` already took the newest sessions and now use the same
  tiebreaker. In the `frequently_asked` and `frequently_unanswered` modes of
  `Client.deep_analysis`, questions with the same count are now ordered by
  their text, so the same ones make the `top_k` cut on every run.
- **`LLMAsJudge` sees what the agent's tools returned** — through
  `Client.evaluate`, the judge's transcript showed a tool call as an empty
  line (`TOOL_COMPLETED: `), so the hallucination and correctness judges could
  not check an answer against the tool results their prompts mention. The
  `AI.GENERATE` and `ML.GENERATE_TEXT` queries read only
  `content.text_summary`, which also left out model replies and remote (A2A)
  agents' replies. They now add those, structured final answers, a tool event's
  name, arguments and result as JSON, and error messages. The Gemini API
  fallback follows the same rule; it used to cut every message at 120
  characters. One event's JSON is cut at 8,000 characters and the transcript at
  200,000. Credential requests, including the `TOOL_PAUSED` row that ADK logs
  with each one, show only the tool's name. Judge prompts get longer, so token
  use rises with the size of the tool results.
- **`BatchEvaluator` sees what the agent's tools returned** — it scores tool
  usage and task completion, but its transcript showed every tool call as an
  empty line and left out the agent's replies and tool errors. It now follows
  the same rule as `LLMAsJudge`, with the same limits and the same handling of
  credential requests, and also reads `LLM_RESPONSE`, `AGENT_RESPONSE`,
  `A2A_INTERACTION` and `TOOL_ERROR` rows. Its prompts get longer too. Events
  without a session ID are left out: one of them made the whole batch return
  no scores. On an events table without the `attributes` column
  (`payload_column_denylist=["attributes"]`), a credential request can't be
  told from other tool events, so they all show only the tool's name.
  Callers now also need read access to the `attributes` and `error_message`
  columns: if a policy tag denies either one, `evaluate_recent_sessions` logs
  the error and returns no scores.
- **`BigFramesEvaluator` sees what the agent's tools returned** — the
  transcript for `evaluate_sessions` and `extract_facets` showed only a tool's
  name, so a wrong or failed result looked like a good one, and left out
  structured replies and remote (A2A) agents' replies. Both now follow the same
  rule as `LLMAsJudge`, with the same limits and the same handling of credential
  requests. On a table without the `attributes` column, every tool event shows
  only the tool's name, as in `BatchEvaluator`. Prompts get longer, and scores
  and facets can change. Callers now also need read access to the `attributes`
  and `error_message` columns; without it, both methods raise BigQuery's error.
- **Question totals no longer stop at `top_k`** — `Client.deep_analysis` and
  `bq-agent-sdk distribution` in the `frequently_asked` and
  `frequently_unanswered` modes added up only the `top_k` questions they
  returned (20 by default), so `total_questions` was too low and every
  `percentage` too high when there were more. Both now count every question
  that matches the filters. The same applies when semantic grouping falls back
  to `frequently_asked`.
- **A context graph rebuild clears decisions a session no longer has, and keeps
  a kept span's candidates unique (#1242, #1201)** — when the decision
  extraction read rows for a session but they now give no decisions (every
  span returned `[]`), `build_context_graph(include_decisions=True)` used to
  skip the store, or leave that session out of it when another session had
  decisions, so its old decision points, candidates and edges stayed. The list
  `extract_decision_points` returns now also carries `sessions_read`, the
  sessions the query returned rows for, and `store_decision_points` replaces
  those sessions even with no new rows. Spans whose extraction failed are still
  kept, a session the query returned no rows for (for example, expired traces)
  keeps its decisions, and a failed query replaces nothing. Lists you build
  or filter yourself behave as before: changing the returned list in place
  clears `sessions_read`, and it isn't used when you pass `keep_spans`. Separately, when `keep_spans` is in use, a
  supplied candidate whose decision is one of the kept decisions is no longer
  inserted next to the stored copy, even when that decision isn't among the
  supplied points, so the candidate and its edge stay unique.
- **The Gemini API judge fails a criterion it couldn't score, even at a
  threshold of 0 (#1201)** — `LLMAsJudge.evaluate_session` recorded `0.0` for
  a criterion whose reply had no usable score (no text, a reply that isn't a
  JSON object, a missing score key, or a score outside 0-10 or not a number)
  and failed it only when `0.0` was below the threshold, so with
  `threshold=0.0` such a session passed. That criterion is now left out of
  `scores` and fails the session at any threshold, as on the
  `ML.GENERATE_TEXT` path (`AI.GENERATE` also leaves a reply with no score
  unscored, but clamps a score outside 0-10 into range); its feedback is the
  reply or a message saying why the score was rejected, and report
  averages no longer include those synthetic `0.0`s. A judge call that
  raises (an API error, a timeout, or `google-genai` not installed) is still
  recorded as a `0.0` score, so strict mode doesn't count it as a parse
  error, but it now fails at any threshold too. An exception with no message
  uses its type name as feedback. An `AggregateGrader` LLM grader still
  counts an unscored criterion as `0.0` when it averages the scores of a
  failed session; a passing session's scores are used as reported, so an
  `LLMAsJudge` subclass that reports its own score names keeps them.

- **Blank trace event types and empty correlation IDs (#1251, #1253)** —
  `Span.from_bigquery_row()` and `TraceEvent.from_bigquery_row()` read empty
  or whitespace-only event types as `UNKNOWN`. `Span.from_bigquery_row()`
  returns `None` for empty `otel_span_id`, `otel_trace_id` and
  `source_event_id` when no fallback supplies a value. Session and selector
  reads match `NULL`, empty, whitespace-only and `UNKNOWN` event types when
  the filter includes `UNKNOWN` or a blank string.

- **`LLMAsJudge` rejects two criteria with the same name (#1201)** —
  `LLMAsJudge(criteria=...)` and `LLMAsJudge.add_criterion()` now raise
  `ValueError` when a criterion name is already used, as
  `CategoricalEvaluationConfig` does for metric names. Scores are reported by
  criterion name, so on the BigQuery paths two criteria with one name shared a
  single score and threshold: a session scored 1/10 and then 9/10, or 9/10 and
  then not scored, could pass, while a direct `evaluate_session` call failed it.
  Code that added the same name twice now gets an error instead. The judge
  also keeps its own copy of `criteria`: criteria given as a generator are now
  judged on every session (before, only the first session was judged and every
  later one passed with no scores), a tuple no longer breaks `add_criterion()`,
  and `add_criterion()` no longer appends to the caller's list. The `add_criterion` docstring also says the judge's score is expected on a 0-10
  scale and is divided by 10 before it is compared with `threshold`.

- **A null in one row's decision extraction no longer fails the whole run
  (#1225)** — `ContextGraphManager.extract_decision_points` (the
  `AI.GENERATE` path, and so `build_context_graph(include_decisions=True)`)
  raised on a row whose typed output held a null: `decisions` (which
  `AI.GENERATE` returns when that row fails), a null decision or candidate, a
  null `candidates` list, or a null `score` or `status`. One such row lost the
  decision points of every row and stopped the pipeline before the property
  graph was created. The same happened for a wrong-typed value (a number where
  a decision, candidate or `candidates` list belongs) and for text `json.loads`
  can't parse, such as an integer longer than Python's digit limit. Now such a
  row or entry is skipped, and the entries after it keep their position in the
  ids. A null or wrong-typed `decision_type`, `description`, `name`, `status`
  or `rejection_rationale` gets the same default as a missing one. A `score`
  that is null, unreadable, a bool, `NaN` or infinite becomes `0.0`; a
  non-finite score used to reach the newline-delimited JSON load of the
  candidates table and fail it for the whole batch.
  `get_candidates_for_decision` (and so `export_audit_trail`) reads a null
  `score` as `0.0` too, instead of returning no candidates.
  A rebuild no longer deletes the stored decisions of a span whose extraction
  failed, since that's often a rate limit or a timeout. A failure is a row
  where `AI.GENERATE` set `status` (it then returns an empty `decisions`
  array, so the query now reads `status` too), returned null, or gave a reply
  that is empty or can't be parsed. Those decisions, their candidates and
  their edges are kept, while the rest of the session is replaced as before.
  A span that returns `[]` with no `status` still clears its old decisions
  when another span of its session produced a decision; a session where no
  span produced one isn't replaced at all, as before.
  When several events share a span and one of them fails, the span is kept
  whole rather than mixing in the others' new rows under the same ids, and
  `store_decision_points` likewise leaves out supplied rows of a kept span.
  `build_context_graph` lists the failed spans under `decision_spans_failed`
  and logs one warning with their count, and reports a failed extraction
  query as `decision_extraction_failed`. The decision-points list that
  `extract_decision_points` returns carries the failed spans
  (`failed_spans`, plus `extraction_failed` when the whole query failed), so
  passing it straight to `store_decision_points` keeps them too;
  `store_decision_points` also takes the spans to keep as `keep_spans`.
  `extract_decision_points` keeps its signature, and `build_context_graph`
  calls both methods with their original arguments, so subclasses that
  override them still work.

- **`summarize_old_context` picks the recent memories by timestamp (#1190)**.
  It kept the end of the list, so with the newest-first episodes of
  `get_session_context` it kept the oldest ones and summarized the most
  recent. The input can now be in any order: a memory without a timestamp
  (`None` or `NaT`) counts as oldest and a naive timestamp is read as UTC. The
  kept memories stay in the order of the input, and the others are summarized
  from oldest to newest.

- **A model reply cut off inside a JSON array is no longer read as its first
  element (#1201)** — when a reply ended before its array closed, such as
  `[{"correctness": 9}, {"correctness":` after hitting the output token
  limit, or partway through a value such as `0.`, `tru` or `\u20` (also
  inside a fenced block that follows prose), `_parse_json_from_text` returned the first object as if it were the
  whole reply, so a judge could score a session from part of an answer. It
  now returns `None`, like any other reply without usable JSON: `LLMAsJudge`
  leaves the criterion unscored with the reply as feedback, the
  `ML.GENERATE_TEXT` batch judge leaves the session unscored, and the
  performance judges and insights
  facets treat it as unreadable. Brackets in prose before an object, such as
  `[1]` or `[see below]`, are still skipped.

- **Reading JSON from a model reply no longer raises on huge numbers or deep
  nesting (#1179)** — `_parse_json_from_text`, which evaluators, insights and the
  performance judge use to read model replies, raised `ValueError` on a
  reply with an integer longer than Python's integer string conversion limit
  (4,300 digits by default; it can be changed with `sys.set_int_max_str_digits`
  or `PYTHONINTMAXSTRDIGITS`) and `RecursionError` on one
  nested too deeply to decode. It now returns `None`, like any other reply
  without usable JSON.

- **More judge replies are left unscored instead of failing or passing (#1188)** —
  on the `ML.GENERATE_TEXT` judge path, a reply with a non-string
  `justification` (such as `9` or a list) raised and sent the whole batch to
  the Gemini API fallback. The justification is now kept as text.
  A score outside 0-10 is left unscored too, as the Gemini API judge
  treats it as invalid. A session with no score for a
  criterion now fails even when that criterion's threshold is 0, as long as
  it has some other score: a reply that put its score under a different key
  (with one criterion or several), or a criterion left unscored while
  another was scored. Before, the missing score counted as 0.0 and passed.
  A session with no score at all, such as when `AI.GENERATE` returns
  `NULL`, already failed. Each criterion now takes its score only from its
  own reply: a field in one criterion's reply that names another criterion
  no longer fills in a missing score or overwrites a real one.

- **A JSON array after prose in a model reply now comes back whole
  (#1194)** — when a reply had text before a JSON array, such as
  `Here are the scores: [{...}, {...}]`, `_parse_json_from_text` returned
  only the array's first object. It now returns the whole array, the same
  as for a reply that is just the array. Brackets in the prose that end
  before the first `{`, such as `[1]`, `tool_calls[0]` or `- [ ]`, are
  skipped, so they can't hide the object after them. A judge reply that is a
  list rather than an object no longer breaks the judges: `LLMAsJudge`
  handles it like any other unreadable reply (the criterion is left
  unscored, with the reply as feedback) instead of failing with a `TypeError`, and the
  `ML.GENERATE_TEXT` batch judge leaves that session unscored instead of
  raising and sending the whole batch to the API fallback. The same goes
  for a reply that is a single scalar, such as `1`, `true` or `"correctness"`.
  This also changes one case that used to be scored: a single verdict
  wrapped in an array after some text, such as
  `Here is my evaluation: [{"correctness": 9, "justification": "ok"}]`,
  used to score 0.9 from the array's first object. It now comes back as the
  list and is treated like a bare `[{"correctness": 9}]` reply, which was
  already left unscored. Elsewhere the same
  reply shape now matches a bare array too: `parse_facet_response` returns a
  default facet, and `PerformanceEvaluator._judge_scores` raises its
  "must contain a JSON score object" error, so that rubric is reported as
  failed.
- **A judge reply with an unreadable score no longer fails the batch (#1184)** —
  the `ML.GENERATE_TEXT` judge path read scores with `float()`, so a score
  that was a word, `null` or an integer too large for a float raised, and
  the run fell back to judging every session through the Gemini API, while
  a boolean or NaN was scored (as `0.1` or `nan`). Such a reply is now left
  unscored, and so is a reply whose JSON holds an integer longer than
  Python's digit limit, which can't be parsed since #1179.
  `parse_classifications` in the categorical evaluator also reports a parse
  error, instead of raising, for an integer longer than Python's digit limit.

- **A `primary_success` of `"false"` no longer counts as a success (#1178)** —
  facet parsing turned the field into a boolean with `bool()`, so the
  string `"false"` (or any other non-empty string or list, or a non-zero
  number) in a model's text reply counted as a success in the insights
  report. Now only a boolean or the string `"true"`/`"false"` (any case)
  is read, and any other value falls back to the default, `false`.

- **Insights text replies with null facet fields no longer raise (#1144)** —
  `parse_facet_response` raised on a reply whose `goal_categories`,
  `friction_types` or `agent_effectiveness` was `null` or the wrong type,
  or that was JSON but not an object. The error discarded the whole
  `ML.GENERATE_TEXT` batch, and the run fell back to extracting every
  session through the Gemini API. It now uses the same field checks as
  `parse_facet_from_ai_generate_row`, and null or wrongly typed fields
  fall back to the defaults: list fields keep only their string items,
  and a non-finite or boolean `agent_effectiveness` (or one too big for a
  float) scores `5.0`.

- **Context graph writes are published in one transaction (#1155, #1161, #1167, #1173)** —
  replacing the business entities, decision points and candidates,
  cross-links or decision edges of a set of sessions now either takes effect
  completely or changes nothing. When BigQuery cancels the transaction
  because of a concurrent update, the write is tried up to three times.
  `ContextGraphConfig.publish_retry_delay_seconds` sets the minimum wait
  before the first retry and defaults to 60 seconds. The second wait has twice
  the base delay, and jitter can add up to 50% to each wait. Each attempt
  uses a fresh job config to avoid duplicate SDK label warnings. Retries log
  at `WARNING`, and the delay setting rejects boolean values. The call returns
  `False` if all attempts fail.

- **Import-lock errors for `Concurrent conflicting update` (#1205, #1212)** —
  when BigQuery reports this error during publish,
  `EvalBenchRun.materialize()` raises the import-lock `ValueError`. Native
  imports use the same publish code, and native span-label sync includes the
  import-lock message in its synchronization error for the same conflict. View
  policy updates on unchanged re-imports also report import-lock conflicts.
  The importers surface these errors without retrying the transaction.

- **`Span.from_bigquery_row()` reads malformed text and latency columns
  (#631)** — a non-string `agent`, `status`, `session_id`, `user_id` or
  `trace_id` (such as NaN) is now `None`, like the span IDs. A missing
  `error_message` is `None` and any other non-string one becomes text (JSON
  for a dict or list), so `Span.summary` no longer raises on it. An
  `error_message` given as bytes that spell a missing value (such as `b""`
  or `b"null"`) or as a masked NumPy value no longer sets `has_error`.
  `latency_ms` given as JSON text that is not an object no longer raises: a
  number is read as the total. `latency_ms` and `time_to_first_token_ms`
  keep only finite numbers (a `Decimal` as a `float`); anything else, such
  as NaN, infinity, a bool or text, is `None`.

- **`TraceEvent.from_bigquery_row()` reads malformed rows like
  `Span.from_bigquery_row()` (#631)** — a non-string `agent` or `status` is
  `None`. A missing `error_message` (such as NaN) is `None` and any other
  non-string one becomes text. `latency_ms` keeps only finite numbers (a
  `Decimal` as a `float`). A bare number in JSON text (such as `"42"`) is now
  read as the total instead of `None`, and a `total_ms` given as text is
  `None`.

- **Ontology materialization reports insert failure reasons (#1164)** —
  `TableStatus.insert_error` and window reports show why a table's insert
  failed. EvalBench staging count errors name the staging table.

- **Table output keeps line breaks in a value on its row (#1142)** —
  `format_output(..., "table")` printed values as they were, so a value
  with a line break split its row and the text after the break fell
  under the first column; a tab shifted the columns after it. Table
  cells now show `\n`, `\r` and `\t` as spaces.

- **Table output keeps other line breaks, and line breaks in keys, on one
  line (#1180)** — table cells now also show the other characters
  `str.splitlines()` splits on (`\x0b`, `\x0c`, `\x1c`–`\x1e`, `\x85`,
  `\u2028`, `\u2029`) as spaces. Column headers, the keys of a flat dict
  and the items of a list of plain values now also show all of these,
  including `\n`, `\r` and `\t`, as spaces. A list of dicts with
  non-string keys (such as `[{1: 2}]`) now renders as a table instead of
  raising a `TypeError`.

- **A `(str, Enum)` key shows its value in a flat dict table too
  (#1193)** — a key such as `EvalCategory.CAPABILITY` showed as
  `capability` in the header of a list-of-dicts table but as
  `EvalCategory.CAPABILITY` in a flat dict table. Both now show
  `capability`. The same goes for any `str` subclass with its own
  `__str__`: both tables show its underlying string. `StrEnum` keys already
  showed their value in both, and a plain `Enum` key still shows as
  `Class.NAME`.

- **`summarize_old_context(preserve_recent=0)` summarizes every memory
  (#1143)** — the list was split with `memories[:-preserve_recent]`, which
  is empty for 0, so nothing was summarized and every memory came back as
  recent. It now splits at `len(memories) - preserve_recent`.
- **Dashboards ignore blank and placeholder error messages (#623)** — the
  Streamlit and Grafana dashboards counted an `OK` event as an error when its
  `error_message` was blank or a placeholder such as `null` or `nan`. They now
  use the same message check as the SDK, so error rates drop where such a
  message was an event's only error signal, and **Top errors** no longer lists
  these messages.
- **Latency reports include zero-duration samples** — the text and JSON
  summaries count 0 ms spans and sessions, including single-event sessions.
  Text and Markdown reports now show per-agent averages even when all
  session totals are missing.
- **Tracing drainer quarantines malformed spool envelopes (#1118)** — a
  spool file that is valid JSON but the wrong shape (a non-object
  envelope, `config` or `row`, or non-string destination fields), as
  well as non-UTF-8, over-deep or huge-integer JSON, is now moved to
  `dead-letter/` with a log line naming the file and reason, instead of
  crashing the drainer on every respawn and blocking the valid events
  behind it. Read errors are still skipped and left in place for a
  later pass.
- **`evaluate --evaluator=llm-judge` checks `--threshold` (#961)** — judge
  scores are on a 0-1 scale, but any threshold was accepted, so
  `--threshold=-1 --exit-code` passed a session scored 1/10 and exited 0,
  and `--threshold=7` failed one scored 9/10. A non-finite value or one
  outside `[0.0, 1.0]` now exits 2 before any query, as in
  `evalbench-score`.
- **`EvalValidator` flags non-finite thresholds (#1071)** —
  `check_threshold_consistency` only looked for thresholds of exactly 0.0 or
  1.0, so a `NaN` or infinite threshold (which `EvalTaskDef` accepts) passed
  validation even though no score can be compared against it. It is now
  reported with severity `error`.
- **Continue materializing later sessions after a partial insert (#1120)** —
  the window job holds the checkpoint before the first failure and
  still exits non-zero. It uses staged batch loads so an immediate
  retry can replace graph rows without waiting for the streaming
  buffer. Budget one load job per populated table per session.
- **The batch-load staging step no longer skips rows quietly (#1137)** —
  `OntologyMaterializer(write_mode="batch_load")` now sets
  `max_bad_records=0` and `ignore_unknown_values=False` on the load, whatever
  the client's defaults for these two are. It reports a table as failed, with
  its existing rows kept, when BigQuery stages a different number of rows than
  were sent.
- **Partial table insert failure no longer reports `ok=true` (#1115,
  #1117)** — a materialize-window run where some tables inserted and
  another table's insert failed used to mark the session ok and advance
  the checkpoint past it, so the failed table's rows were permanently
  lost once the session left the overlap window (15 min by
  default), with every run reporting success. Such a session now reports
  `materialization_failed` (`ok=false`, CLI exit 1) and the checkpoint
  is held before it, so it is retried on subsequent runs while it
  remains inside `lookback_hours` (backfill runs ignore
  `lookback_hours`; re-run the same window). **Operator-visible
  behavior change:** runs that previously reported `ok=true` despite a
  partial insert failure will now fail and hold the checkpoint until
  the insert succeeds. `cleanup_status="delete_failed"` alone (e.g.
  streaming-buffer pinning) remains non-fatal, as before.
- **`--format table` keeps columns aligned with long keys (#1070)** — table
  columns were capped at 40 characters, but a header longer than that was
  printed in full, so the header line ran wider than the separator and the
  rows, and later columns no longer lined up. A long header now widens its
  column. Values still don't widen a column past 40 characters, and each
  value is cut to its column width.
- **`match_golden_qa` skips golden entries without a question (#1069)** — a
  `golden_qa` entry with no `question` key raised `KeyError`, and one whose
  question was empty, whitespace-only or not a string was sent to the
  embedding call. Such entries are now skipped with a warning, session
  questions use the same check, and the match still reports the right
  golden entry.
- **`LLMAsJudge` rejects thresholds outside 0-1 (#961)** — judge scores are
  on a 0-1 scale, but the Python API and the remote function's `judge`
  operation took any threshold, so `5` or `NaN` could fail a session scored
  9/10 and `-1` pass one scored 1/10. `LLMAsJudge.add_criterion()` and the
  pre-built judges now raise `ValueError`, as
  `PerformanceEvaluator.add_rubric()` does, and the remote function returns
  it as an `_error` reply.
- **Failure judge request sizing (#1065)** — requests get an error reply
  without being sent if a BigQuery helper raises `AttributeError` or
  `TypeError` while building the request body for sizing.
- **Session dossier quote boundaries (#1066)** — when `text` exactly matches
  `text_summary`, the dossier aligns it with `content_parts` to preserve
  separate quote ranges for each text part.
- **Failure judge sizing diagnostics (#1087)** — sizing error replies include
  the exception class and installed BigQuery client version, with `unknown`
  for missing, blank or non-string versions.
- **Embedding fallback and legacy failure reporting (#1032)** — embedding
  indexes now fall back to response text when summaries are blank, and legacy
  embedding failures emit one summary warning while retaining per-row status
  metadata.
- **`gm import-dataplex-glossary` skips entry links with blank reference names
  (#833, #1085)** — Links with an empty or whitespace-only reference name
  count as skipped in the import summary.
- **`gm import-dataplex-glossary` fails on malformed entry-link pages
  (#833)** — A `LookupEntryLinks` page whose `entry_links` is present but
  falsy and not a collection (`None`, `0`, `""`) was read as an empty
  page, and a `next_page_token` that is set but isn't a string (bytes, a
  number) was read as the last page, so the import could exit 0 with the
  links read so far. Both now fail the import as unreadable pages. Real
  SDK responses are read as before; a custom `catalog_client` that
  returns `entry_links=None` for a page with no links should return `[]`.

- **`gm import-dataplex-glossary` fails on malformed list pages
  (#833)** — A category or term page whose `categories` or `terms` is present
  but isn't a collection of items now fails with `import-api-error`. A
  string, bytes or a mapping does not count as a collection. A falsy value
  (`None`, `0`, `""`) used to be read as an empty page, so categories or terms
  could be left out without an error. The Google client is not affected: it
  returns an empty repeated field. A custom client that returns `None` for a
  page with no categories or terms should return `[]`.

- **`gm import-dataplex-glossary` fails on prematurely exhausted
  entry-link pagers (#833)** — A `LookupEntryLinks` pager that ends with a
  non-empty `next_page_token` now fails the import with the term and
  lookup location instead of emitting a partial ontology.

- **`gm import-dataplex-glossary` fails on prematurely exhausted
  list pagers** — A category or term response pager whose pages end with
  a non-empty string page token now fails the import instead of emitting
  a partial ontology.

- **Hardened categorical evaluation parsing, report distributions, and config
  validation (#1000)** — `build_categorical_report()` now counts only
  validated, non-error classifications for configured metrics into
  `category_distributions`, preventing unrecognized labels (including echoed
  trusted judge context) from leaking into distributions or `summary()` and
  avoiding `KeyError` on unconfigured metric results. `parse_classifications()`
  now handles non-string `raw_json`, catches `RecursionError` on deeply nested
  JSON, ignores non-string/unhashable `metric_name` entries, stops coercing
  `null`/boolean/numeric `category` values via `str(...)` into valid labels,
  and handles non-string `category` or `justification` values without raising
  `ValidationError`. `CategoricalMetricCategory`, `CategoricalMetricDefinition`,
  and `CategoricalEvaluationConfig` now reject blank names, duplicate metric or
  case-insensitive category names, configs with empty `metrics` or
  empty-category metrics, boolean numeric options, and non-finite or negative
  `temperature` values.
- **`gm import-dataplex-glossary` names the term and location of a
  failed entry-link lookup (#833)** — A client failure or an unreadable
  page during `LookupEntryLinks` was reported without the term, which is
  hard to trace on a large glossary. Client and page errors now start
  with `Dataplex LookupEntryLinks for term '<term resource name>' in
  location '<location>'`, like the existing per-term limit error, without
  adding the request's page token. The client's exception text is kept
  as is, it stays the cause, and the permission or credentials hint is
  kept.

- **`PerformanceEvaluator` rubric names (#991)** — A custom metric can
  no longer fill in for a failed rubric and skew multi-trial averages.
  With `use_llm_judge=False`, a custom metric can still use a registered
  rubric's name without inheriting its threshold. `add_rubric` raises
  `ValueError` if the same name is registered twice.

- **LLM judge row errors (#769)** — If `AI.GENERATE` or
  `ML.GENERATE_TEXT` reports an inference error for a session, the judge
  excludes the entire session from `total_sessions`, `pass_rate` and score
  averages, even if another criterion failed its threshold. Strict mode
  counts these errors separately from `parse_errors`. Both `evaluate` and
  `evalbench-score` exit 1 with `--exit-code` if any session was unevaluated.

- **Legacy inference failures are visible without discarding successful rows
  (#976)** — legacy semantic grouping now retains
  `ml_generate_text_status`, and `QuestionDistribution.summary()` reports
  questions excluded after inference failures. Legacy embedding generation
  emits one summary warning with failed and total row counts while preserving
  each row's `ml_generate_embedding_status` in `EmbeddingResult.metadata`.
  Index rebuilds skip blank source text, retain successful embeddings when only
  some rows fail, warn with failed and total row counts, and fail closed when
  every non-empty row fails.

- **`evaluate_categorical` honors an explicitly selected default model
  (#981)** — When `config.endpoint` is explicitly set to the default
  model, the evaluation uses and records that model even if the client
  specifies a different model or a Vertex AI endpoint URL.
  Use `model_dump(exclude_unset=True)` when saving a config to preserve
  the distinction between omitted and explicitly set endpoints.

- **Hardened `PerformanceEvaluator` batch, threshold, and JSON handling
  (#983)** — `PerformanceEvaluator.evaluate_batch()` now rejects invalid
  `concurrency` values (booleans, non-integers, and values below `1`, such as
  `0`, which previously deadlocked `asyncio.Semaphore(0)`) with `ValueError`,
  even for empty datasets, and forwards `custom_metrics` and `trace` from each
  dataset item to `evaluate_session()` (matching
  `MultiTrialPerformanceEvaluator.run_trials_batch()`). `add_rubric()` now
  rejects non-finite, boolean, non-real, overflowing, or out-of-range
  (`not 0 <= threshold <= 1`) thresholds, and `evaluate_session()` validates
  `thresholds` as a mapping of finite non-boolean real numbers before trace or
  judge calls (so `NaN` thresholds no longer pass failing scores) while
  rejecting boolean, non-real, and overflowing `custom_metrics` returns as
  per-metric errors. `TraceEvent.from_bigquery_row()` no longer
  raises `AttributeError` or `RecursionError` when a JSON-string
  `latency_ms` decodes to a non-object or overflows recursion, and
  `llm_judge_evaluate()` passes `default=str` when serializing actual and
  expected trajectories.

- **`LLMAsJudge` reports an empty judge reply** — the Gemini API judge
  called `response.text.strip()`. When `response.text` was `None` (for
  example when thinking used up `max_output_tokens`), the criterion
  scored 0 with the feedback "'NoneType' object has no attribute
  'strip'"; an empty or whitespace-only reply scored 0 with no
  explanation. Both now leave the criterion unscored, and the feedback and
  a warning say the model returned no text, with the finish reason or the
  prompt's block reason.

- **Insights API fallbacks report empty or cut-off replies (#769)** —
  `extract_facets_via_api`, `run_analysis_prompt` and
  `generate_executive_summary` no longer fail on `None.strip()` when the
  model returns no text. A session whose facet reply is empty keeps an
  empty facet, and the analysis section and executive summary say the
  model returned no text, with a warning naming the finish reason or the
  prompt's block reason. All three calls now use a 2048-token cap (the
  facet and summary calls had 1024) and no temperature, the same config
  as the memory service helpers. They keep the low thinking level only
  for Gemini 3 and later: a caller-supplied Gemini 1.x or 2.x model gets
  no thinking config, since those models reject `thinking_level`. The shared
  reply check also warns when a reply stopped for a reason other than a
  normal stop (for example `SAFETY` or `RECITATION`), not only at
  `MAX_TOKENS`. Reply warnings still come from each caller's own module
  logger.

- **`Client` no longer treats a Vertex AI endpoint URL as a BQML model
  (#769)** — `Client._is_legacy_model_ref` counted the dots in an
  `https://` endpoint URL, so a client built with a full Vertex AI URL
  sent the LLM judge and insights down the legacy `ML.GENERATE_TEXT`
  path and swapped the URL for the default model in
  `evaluate_categorical`. It now skips `https://` URLs, like
  `feedback._is_legacy_model_ref` already does. BigQuery still gets the
  full URL, while `evaluate_categorical`'s NULL-row retries and Gemini
  API fallback get the model name at the end of the URL's path, the
  same way the insights API calls already did.

- **Memory service LLM helpers report empty or cut-off replies (#761)** —
  `ContextManager.summarize_old_context` and the `UserProfileBuilder`
  pattern extraction now log a warning with the finish reason when
  `gemini-3.8-flash` returns no text (instead of failing on
  `None.strip()` behind a generic error), the block reason when the
  prompt was blocked, and a warning when a reply hits
  `max_output_tokens`. Both calls now ask for a low thinking level, so
  thinking leaves room under the 2048-token cap (left out on
  google-genai releases before 1.51.0, which have no `ThinkingLevel`),
  and no longer send `temperature=0.3`, which Gemini 3.x ignores.

- **Real-time error analysis asks for JSON and skips failed calls (#856)** —
  `deploy/continuous_queries/realtime_error_analysis.sql` called
  `AI.GENERATE_TEXT` with no options, so an empty, truncated (default
  1024-token cap, which thinking tokens also use) or prose-wrapped reply
  stored a row with NULL category, severity and action, and a failed call
  did the same. The call now passes `model_params` with
  `response_mime_type: application/json`, a response schema with the
  category and severity values, `max_output_tokens: 8192` and
  `thinking_level: LOW`. Rows whose `status` reports an error, whose result is
  NULL or blank (a blocked or cut-off reply), or whose result does not satisfy
  `SAFE.PARSE_JSON(classified.result) IS NOT NULL` are skipped; those errors
  stay in `agent_events`. The header and README also list the `REGION` and
  `CONNECTION_ID` placeholders, the same-location requirement and the global
  endpoint for regions such as `asia-south1`, with a data-residency note.

- **Embedding index keeps response-only events' text (#845)** —
  `EmbeddingSearchClient.build_embeddings_index()` kept events whose content
  has only a `response` (no `text_summary`), but stored and embedded their
  `text_summary`, so those rows got NULL content. Both the `AI.EMBED` and the
  legacy `ML.GENERATE_EMBEDDING` paths now store and embed the `text_summary`
  and fall back to the `response`, the same value the row filter checks.
  Rebuild the index to refresh existing rows.

- **Semantic drift survives a failed embedding (#845)** — a failed
  embedding gives a NULL cosine distance. BigQuery sorted it first, so it
  became every golden question's closest match, and the NULL comparison
  then raised `TypeError`, which made `compute_drift` drop to keyword
  overlap. The closest match now ignores NULL distances. A golden question
  left with only NULL distances (its own embedding failed) counts as
  uncovered, with no `closest_production`, a warning, and the count in
  `details["null_distance_count"]`. Production rows whose embedding failed
  are counted in the same query (before deduplication) and reported in
  `details["failed_production_embedding_count"]` with a warning, so a burst
  of production failures no longer passes as real drift. When every
  distance is NULL, `compute_drift` still falls back to keyword overlap
  with a warning instead of reporting 0% coverage. The drift queries also
  skip blank and duplicate golden questions and blank production text, the
  Python loaders skip whitespace-only golden and production questions, and
  neither query passes an empty or mismatched (failed) embedding to
  `ML.DISTANCE`. Golden questions that differ only in case or surrounding
  whitespace are matched, counted and reported once, keeping the closest
  usable distance, so a mix of spellings and failed embeddings can't
  report 100% coverage or list one question as both covered and
  uncovered.

- **Claude Code hook counts transcript token usage once per message** —
  Claude Code writes one transcript line per content block and repeats the
  message's `usage` on each, so `Stop` and `SubagentStop` rows could report
  inflated `usage_metadata` token counts. Usage is now counted once per
  `message.id`. Rows already written are not changed.

- **Remaining SDK runtime defaults use `gemini-3.8-flash` (#769)** —
  BigFrames evaluation, context and ontology graph extraction, materialization,
  and their CLI options no longer default to the retired
  `gemini-2.5-flash`. Explicit endpoint values still override the default.
  BigFrames evaluation expands Gemini 3.x short names to the global publisher
  URL when its query runs in `asia-south1`, where BigQuery requires it.
- **Scheduled context-graph jobs defer to the SDK endpoint default (#769)** —
  `run_job.py` no longer falls back to the retired `gemini-2.5-flash`. Jobs
  with `BQAA_ENDPOINT` unset use the SDK default once their image is rebuilt
  with this version and redeployed. Setting `BQAA_ENDPOINT`, `--endpoint`, or
  Terraform `endpoint` still pins a model.
- **`AggregateGrader` honors per-grader `weight=` and rejects invalid weights/scores (#916)** —
  weights passed to `add_system_grader`, `add_code_grader`, `add_llm_grader`,
  `add_performance_grader`, and `add_custom_grader` are now applied by
  `WeightedStrategy` when a grader is not explicitly overridden in
  `WeightedStrategy(weights=...)`, also when a `WeightedStrategy` subclass
  forwards the results (or a shallow copy of them) to `super().aggregate()`;
  `WeightedStrategy` now copies the `weights` mapping it is given. A weight
  must be a finite, non-negative `numbers.Real` and a threshold a finite
  `numbers.Real` of either sign (for example `fractions.Fraction`; `bool` is
  rejected). Other weights and thresholds raise `ValueError`, including values
  too large for `float` such as `10**400` and negative weights that round to
  `-0.0`. Zero total weight fails closed even at `threshold=0.0`, and
  non-finite scores in `GraderResult.scores` fail closed across
  `WeightedStrategy`, `BinaryStrategy`, `MajorityStrategy`, and
  `AggregateGrader._run_grader()`. With `WeightedStrategy`, a positively
  weighted grader that reports non-finite or overflowing scores, or that in
  `AggregateGrader.evaluate()` raises, returns no `GraderResult`, or has its
  result sanitized (including an invalid `PerformanceEvaluator` run), fails
  the verdict at any threshold, including `threshold <= 0.0`, while
  `final_score` stays finite. A custom grader's result with non-finite scores
  keeps its `GraderResult` subclass and extra fields when it is marked failed.
- **Vector search handles unusable embeddings and invalid limits (#898)** —
  `EmbeddingSearchClient` excludes empty, zero-norm, or
  dimension-mismatched stored vectors, filters null, NaN, and infinite
  distances before applying `top_k`, and rejects invalid query embeddings,
  non-positive recency windows, and invalid numeric arguments before querying
  BigQuery.
- **AI/ML clients use their `connection_id` (#898)** — `BigQueryAIClient`'s
  connection (or the per-call `generate_text(connection_id=...)` override) is
  now passed to `AI.GENERATE`, and its connection to `AI.EMBED`.
  `EmbeddingSearchClient` also accepts an optional connection for the
  `AI.EMBED` index build. A non-string connection is rejected and a blank one
  is treated as unset.
- **Response-text extraction skips missing candidates (#631)** —
  `extract_response_text_from_dict()` and the `bqaa_extract_response_text`
  UDF now fall through from a NaN or `pd.NA` candidate to the next key instead
  of returning NaN or raising; other falsy values fall through as before. The
  string wrapper and the UDF return a top-level non-finite JSON number (bare
  `NaN`, `Infinity`) as its text, matching the trace loaders. Re-register the
  Python UDF to update deployed copies.
- **Bare non-standard JSON constants remain trace response text (#631)** —
  A content value that is exactly a bare `NaN`, `Infinity`, or `-Infinity`
  now keeps its text instead of being treated as missing.
- **Continuous-query error classification with placeholder messages (#856)** —
  `deploy/continuous_queries/realtime_error_analysis.sql` now treats `''`,
  `<na>`, `nan`, `nat`, `none` and `null` messages as missing in the prompt, as
  its filter already does, so the model sees the `event_type` (or the `status`
  when `event_type` is blank) instead of the placeholder.
- **Continuous query templates pass a start time to `APPENDS()`** — without
  one it starts at table creation, so the query failed to start on a table
  older than the time travel window. All four templates now start at
  `CURRENT_TIMESTAMP() - INTERVAL 1 SECOND`, which also gives dry runs and
  normal analysis a positive-width range. To resume a stopped query, pass
  `continuous_query_info.output_watermark` from `INFORMATION_SCHEMA.JOBS` as
  the start time, as described in `deploy/continuous_queries/README.md`.
- **`NativeAgentEventsRun.from_bigquery(session_ids=[])` returns an empty
  run** — an empty `session_ids` sequence was treated like `None`, omitting
  `WHERE session_id IN UNNEST(@session_ids)` and scanning the entire
  `agent_events` table. It now returns an empty `NativeAgentEventsRun`
  without querying BigQuery; `None` keeps reading all sessions, and
  `evalbench-native-import` normalizes an empty `--session-id` list from
  older Typer releases to `None`.
- **`BigFramesEvaluator.extract_facets(session_ids=[])` selects no sessions
  (#860)** — an empty list was treated like `None`, so up to `max_sessions`
  unrelated sessions were sent to `AI.GENERATE`. It now returns an empty
  frame; `None` keeps the previous default.
- `build_embeddings_index()` writes the index to `embeddings_table`, the
  table `EmbeddingSearchClient.search()` reads, instead of
  `{embeddings_table}_indexed`, adds `PARTITION BY DATE(timestamp)
  CLUSTER BY user_id, event_type`, and rejects `embeddings_table` values that
  equal `source_table` or match a trailing-`*` `source_table` wildcard
  (case-insensitive) with `ValueError`; the unused
  `_CREATE_EMBEDDINGS_TABLE_QUERY` is removed. Each build replaces the entire
  `embeddings_table` with the last `since_days` window. **Upgrade note:** the
  `_indexed` table is no longer refreshed, so a `search()` or
  `BigQueryMemoryService(embeddings_table_id=...)` that reads it should read
  `embeddings_table` instead; an existing unpartitioned table with that name
  must be dropped before the first build, because BigQuery does not replace a
  table with a different partitioning spec (and because
  `build_embeddings_index()` catches query errors, logs them, and returns
  `False`, callers that ignore the return value will silently fail to refresh
  until it is dropped). (#898)
- `Span.from_bigquery_row` and `TraceEvent.from_bigquery_row` check masked
  NumPy object cells before reading their array payloads, so hidden values and
  self-references remain absent. (#878)
- `BigFramesEvaluator.evaluate_sessions()` and `extract_facets()` now
  materialize `session_id` together with the struct returned by
  `bigframes.bigquery.ai.generate()` via `.cache()` before unpacking with
  `.struct.explode()` (so `AI.GENERATE` runs once per session), normalize and
  forward `connection_id`, `model_params`, and `location`, and retain `status`
  while omitting `full_response`. Both methods accept a positive `days` window,
  validate identifiers and positive whole-number limits, order default selection
  by the latest event, and use all supported content fallbacks. Explicit facet
  session IDs are escaped and are no longer truncated by `max_sessions`. (#857)
- `Span.from_bigquery_row` and `TraceEvent.from_bigquery_row` convert NumPy
  dictionary keys in `content` and decode JSON from zero-dimensional NumPy
  string arrays in `content` and `attributes`. Non-object JSON and non-text or
  masked zero-dimensional attribute values fall back to `{}`; cyclic and
  masked `content` values and NumPy matrices are normalized without recursive
  failures. (#631, #865)
- `realtime_error_analysis.sql` calls `AI.GENERATE_TEXT` as a table function
  on a remote model and keeps a prompt when `error_message` is NULL by
  falling back to `event_type`. (#623)
- Rows whose `AI.GENERATE` call failed (non-empty `status`) are excluded from
  question category counts and facet metrics, with the excluded count shown
  in summaries, and batch evaluation reports the `AI.GENERATE` error instead
  of a parse error. (#848)
- **`AI.GENERATE` queries in feedback, insights and the AI/ML wrappers now
  compile** — the five templates called `AI.GENERATE` as a table
  function and passed flat `model_params`. They now call it as a scalar
  function in a subquery, nest the options under `generationConfig`, and pass
  `output_schema` as a literal. Output token limits fixed in SQL are now 2048;
  `generate_text()` returns `""` and logs the status when the result is NULL.
  `BigQueryAIClient` and `BatchEvaluator` default to `gemini-3.8-flash`. (#812)
- **`bigtable_dashboard.sql` uses the `CLOUD_BIGTABLE` export shape (#814)** —
  it now sets the required `uri`, keeps only `columnFamilies` in
  `bigtable_options`, and writes the metrics as a `STRUCT` named `metrics`,
  with the event time cast to `STRING` as `event_timestamp`.
- `SessionTrace.extract_tool_trajectory()` no longer raises on a non-string
  `event_type` such as pandas `NA` (follow-up to #830/#831; #836).
- `TraceReplayRunner.replay_session()` no longer raises on a non-string
  `event_type` such as pandas `NA`: it matches such events as `UNKNOWN`;
  full and step replay pass the original event unchanged to `step_callback`;
  `tool_only` replay skips it (follow-up to #836; #840, #843).
- **Legacy BQML model paths compile again** — the judge, facet,
  analysis, semantic grouping, semantic drift and embedding templates called
  `ML.GENERATE_TEXT` / `ML.GENERATE_EMBEDDING` in `SELECT` position. Both are
  table-valued functions, so they now appear in `FROM`, and the text queries
  read `ml_generate_text_llm_result` with `flatten_json_output`. (#813)
- A non-string `event_type` (for example pandas `NA`) no longer raises in
  `Span.label`, `Span.summary`, `Span.tool_name`, `Span.failure_context`,
  `Trace.errors()`, `Trace.tool_calls`, `Trace.final_response` or
  `SessionTrace.extract_final_response`; these read it as `UNKNOWN`.
  (#631 / #621)
- `Client` now resolves SQL `AI.CLASSIFY` and `AI.GENERATE` endpoints from an
  injected `bq_client.location` before falling back to `Client.location` and
  dataset metadata lookup, matching the effective BigQuery job location when
  `bq_client` is configured via `make_bq_client()` or disagrees with
  `Client.location`; `scripts/README.md` also clarifies that direct
  (non-BigQuery) judging uses `GOOGLE_CLOUD_LOCATION` (`global`, `us`, or `eu`,
  kept separate from `DATASET_LOCATION`). (#755)
- Streaming trigger parsing now treats pandas NA, NaN, and NaT trigger fields,
  plus 0-d NumPy NaN and NaT values, as missing instead of raising or keeping
  them as raw field values. Missing optional trace and span IDs (pandas NA,
  NaN or NaT) become `None`, while legacy falsy-value handling remains
  unchanged. (#796 / #804)
- Streaming missing-value detection now handles comparison result types with
  non-string module metadata without raising. (#811)
- Streaming-evaluation trigger classification now handles nullable event,
  status, and error-message values without changing which strings launch an
  evaluation. (#623)
- The Streamlit dashboard setup lineage check now treats a backspace outside
  quoted tokens as GoogleSQL whitespace, so braced `GRAPH` subqueries using it
  are reported as unverified. (#797)
- The Streamlit dashboard setup lineage check now treats custom multi-source,
  subquery, `UNNEST`, and table-function view SQL as unverified and no longer
  mistakes `IS [NOT] DISTINCT FROM` operands for source tables. (#724)
- `PerformanceEvaluator` now defaults its LLM judge to `gemini-3.8-flash`
  instead of `gemini-2.5-flash`, which was retired on Vertex AI on 2026-10-20,
  and gives the built-in judge prompts the same 2048 output tokens as custom
  rubrics. An explicitly passed `llm_judge_model` is still used as given. (#769)
- `Span.from_bigquery_row()` now reads `content_parts` in order from any
  iterable, including lists, tuples, one-dimensional NumPy arrays, pandas
  Series, generators and objects iterable through `__getitem__`. A
  zero-dimensional NumPy array reads as no parts instead of raising; strings,
  bytes, bytearrays, mappings and a single top-level BigQuery `Row` (STRUCT)
  value are still not read as collections of parts. Elements that are neither
  mappings nor BigQuery `Row`s, such as a stray string, a custom record object
  or a pandas Series used as an individual part, are skipped instead of failing
  the row; `Row` elements in a list are read as parts. Direct callers with
  such `.get`-only records should build an explicit dictionary of part fields,
  for example `{"text": record.get("text")}`; callers with a pandas Series
  should use `.to_dict()` first. Before #728 they were read through `.get`.
  (#631 / #707, #712 / #728)
- `Span.from_bigquery_row()` now reads a content part that is itself a mapping
  without callable `.get` through `dict(...)` when its `keys()` is callable,
  or copies it key by key from iteration otherwise, instead of raising
  `AttributeError`. It also reads a part's `object_ref` when it arrives as a
  BigQuery `Row` or another non-dict mapping instead of leaving `object_ref` as
  `None`; a pandas `NA` `object_ref` now reads as no reference instead of
  raising `TypeError`. If copying a mapping without a callable `.get` raises
  `LookupError`, the reader skips the part or sets its `object_ref` to `None`.
  (#729 / #733, #735 / #738, #742 / #745, #749 / #759)
- Published native `content_parts` text nested too deeply to decode now
  reads as no parts instead of raising `RecursionError` and stopping the
  publish; the shared EvalBench importer keeps such text as text (#668 /
  #698).
- A tool call whose error is missing (`None`, float or NumPy `NaN`, pandas `NaT`
  or `NA`, blank text, or the text `null`, `none`, `nan` or `<NA>` in any case)
  and whose status is present and is not OK, completed or success, ignoring case
  and surrounding whitespace, now publishes `TOOL_ERROR` with the status as its
  error; in 0.8.0, any of these but `None` published `TOOL_COMPLETED`. A tool
  call whose status is omitted or missing in any of the same forms, and whose
  error is missing, still publishes `TOOL_COMPLETED`. With a padded OK,
  completed or success status (for example, `OK `), only a `None` error changes,
  from `TOOL_ERROR` to `TOOL_COMPLETED`; the other missing forms already
  published `TOOL_COMPLETED` in 0.8.0. Adapter fingerprints hash the source
  rows, which this does not change, so an affected job re-imported under the
  same `import_version` reports unchanged; use a new `import_version` or
  `replace=True` to republish it. Native `content_parts` given as a sized
  container of parts other than a list or tuple (for example, a NumPy array, a
  pandas Series or its `.array`, or a `collections.deque`) whose mapping parts
  hold pandas `NA` or `NaT` now include the normalized parts in the results
  fingerprint, so an import made before this change is no longer reported
  unchanged. Under an existing explicit `import_version` it reports a
  fingerprint conflict (use a new version), while an import without one derives
  a new `import_version`. A sized single-pass iterator such as NumPy
  `ndarray.flat` is read once into a list at ingestion, so it hashes like a list
  and fingerprinting and every publish see the same parts. Fingerprints of all
  other rows are unchanged. (#692 / #711)
- `NativeAgentEventsRun` checks its arguments before reading `source_events` and
  copies each row once, so `from_agent_events` and `from_bigquery` construction
  peak memory returns to the 0.8.0 level when `content_parts` are ordinary
  materialized containers such as lists, tuples, or arrays. A NumPy buffer
  reused and refilled for each row and exposed as `.flat` keeps each row's own
  parts when `source_events` yields each row before the refill (a lazy iterable
  passed to `from_agent_events` or the constructor). Rows collected first, as
  `from_bigquery` does, can still share the last values. Validation errors,
  errors from iterating `source_events`, and `dict(row)` errors leave every
  parts iterator untouched. NumPy `ndarray.flat` iterators, including
  `broadcast_to(...).flat`, are snapshotted from their base as each row is
  copied and never advanced. In `np.broadcast(...).iters`, components whose
  length matches their base size take that snapshot path; expanded components
  are materialized after all rows are copied. Other single-pass iterators are
  also deferred, but a later iterator can still raise after an earlier one was
  consumed.
  Subclasses that override `__post_init__` must call the base hook before
  reading `source_events`. (#726 / #732, #737 / #752, #753 / #754, #757,
  #772)
- **`failure_judge` and `session_dossier` follow-ups from the #607 review
  (#609)** — quotes, request sizing, the task turn and judgement calls:
  - `verify_quote()` no longer accepts text the dossier or the producer
    put inside a value: the newline or ` | ` between two text parts of a
    user message or a model turn (so a quote cannot span an omitted image
    or two answer parts), and the producer's `...[TRUNCATED]` mark
    wherever a value holds it, also when the dossier's own cut falls
    inside it (the task, the expected answer and context values, a
    tool's purpose, arguments, code and result, an error message, the
    final response). For a user message the ADK plugin logs as a
    `text_summary` (its text parts and function response labels joined
    by ` | `) plus `content_parts`, the text parts are found in the
    summary, so a quote cannot span an omitted image or file (an inline
    `text/plain` file included) or a function response label; a summary
    that does not match its parts in exactly one way (code entries, for
    example) stays one value.
    The dossier text and digest are unchanged.
  - A zero-width space between two whitespace runs no longer makes a
    quote of that text impossible to match.
  - The dossier's task is the user message of the run's turn when that
    message, or every message, has no `invocation_id`, instead of the
    session's first question. A message that carries another run's
    `invocation_id` is never the task; a run with no message in its turn
    shows `(no task text recorded)`.
  - A `judgement call` reply must name a `runner_up` category other than
    `primary_category` and give a rationale; otherwise it is rejected and
    sent back for repair. The system prompt states this, so the prompt
    hash changes. `unknown` replies are unaffected.
  - `BigQueryJudgeBackend` checks `max_request_bytes` against the request
    body the client sends, including its `default_query_job_config` and
    the SDK labels, instead of an estimate. This includes
    google-cloud-bigquery releases before 3.10, which have no public
    `default_query_job_config`. The error for a request that is not sent
    now gives the body size.
  - `BigQueryJudgeBackend` settings (`endpoint`, `connection_id`,
    `temperature`, `max_output_tokens`, `max_request_bytes`,
    `is_remote_model`, `model_id`) are read-only; assigning one raises
    `AttributeError` instead of skipping validation. The `JudgeBackend`
    protocol declares `model_id` as a read-only property to match.
  - Endpoints must be complete Vertex AI resource names or URLs
    (`projects/P/locations/L/publishers/X/models/M`, `.../endpoints/E` or
    `.../models/M`), and a project id may hold `.` only in a domain
    prefix, for endpoints and connections. `alpha.beta.gamma.delta` and
    `projects/analytics` now raise `ValueError`.
  - Building a dossier over its budget no longer holds every step body at
    once.

### Examples (repo side, not in the wheel)

- **Semantic ontology loop demo, first of four parts (#938)** —
  `examples/semantic_ontology_loop/` runs offline on SYNTHETIC data with
  `run.py --stage m1`. It reads and writes OKF concept files byte for byte,
  applies an approved retention credit once to an in-memory ledger, refuses
  telemetry events that are not on an allowlist, and checks an ablation harness
  with and without context. No model is called.

- **Skill-evolution job's bottleneck tool uses `EVOLUTION_MODEL_ID`
  (#746)** — `detect_bottleneck_tool` called `detect_bottleneck` without a
  model, so the orchestrator's bottleneck classification always used the
  function's literal default, and `run_coevolution` then reused that
  cached result even when `EVOLUTION_MODEL_ID` named another model. It now
  passes `EVOLUTION_MODEL_ID`, like `run_coevolution` does. The job README
  also lists the quality-report judge default (`gemini-3.8-flash`) for
  `EVAL_MODEL_ID` instead of a dash.

- **Failure diagnosis notebook, section 7 and example checks (#691)** —
  `examples/failure_diagnosis_demo.ipynb`:
  - `fetch_session_rows` also refuses a session id whose rows come from
    more than one experiment, `custom_tags` scope or EvalBench import
    (`job_id`, `import_version`), not only more than one user or root
    agent, and the error names what differs. Rows with no experiment and
    no `custom_tags` (missing, null or `{}`) are shared rows of the run,
    as in the SDK client, and do not make a second run.
  - The two example checks anchor only on a step that has a `span_id`
    and return `None` when there is none, so a NULL `span_id` no longer
    raises `ValueError` and stops the rules loop.
  - The live loop prints each session's judge status, the reason on
    `error` or `invalid`, and the exclusion on `excluded`.
  - Section 7 sets `LOCATION` (`BQ_LOCATION`, default `US`) and passes it
    to `Client`, so the `AI.GENERATE` judge query runs in the dataset's
    region.
  - `files_read` reads the `open()` mode from the code's syntax tree:
    `open('weather.csv')` and `encoding='ascii'` count as reads, and the
    `x` and `+` modes as writes. A file path is never taken for a mode,
    so `fs.open('data/rain.csv', 'rb')` is a read, and only the arguments
    of a write call are skipped, so a `read_csv` earlier in a multi-line
    chain ending in `.to_dict()` still counts.
  - The notebook test drops only the SDK install line and fails on any
    other shell or magic line.

## [0.8.0] - 2026-12-01

### Release highlights

A minor release: it adds public API, and some existing calls now pick
final answers, count errors and read nullable values differently (see
Added and Fixed). In the wheel: `rule_taxonomy` labels a failed session
with offline rules (#594), and `session_dossier`, `failure_judge` and
`failure_diagnosis` add an LLM judge whose evidence must be quoted from
the session and a rule that accepts a label only when the judge and the
rules agree (#607); `bq-agent-sdk views create-all --dry-run` and
`ViewManager.plan_all_views()` preview the view plan without changing
BigQuery and keep planning the other views when one fails to render
(#641, #664); `Span` keeps the events table's `is_truncated` flag
(#593); and `gm import-dataplex-glossary` imports a Knowledge Catalog
(Dataplex) Business Glossary into an ontology (#613).
`Trace.final_response`, `SessionTrace.extract_final_response()` and the
SQL judge no longer take a tool call, an empty turn or an earlier
invocation's answer as the final answer, and `PerformanceEvaluator` now
fetches `AGENT_RESPONSE` rows by default (#593, #601), so judge and
response-match results can change for those sessions. The Python error
checks no longer count a blank or placeholder `error_message` as an
error or raise on a nullable status (#622), and the SQL error filters
and session summary queries now match them and no longer drop rows
whose `event_type` or `status` is NULL (#624), so error counts and
`has_error` filters can change; redeploy generated Python UDFs to pick
this up. `rule_taxonomy` gets the same error-message and nullable-status
handling before its first release (#618, #620), and trace loading and
native-event publishing handle missing, nullable and NumPy values (#626,
#630, #633, #637, #655). No exported name, signature or serialized field
is removed or renamed; `Span` gains `is_truncated` and `TraceEvent` gains
`invocation_id`, each as its last field. The wheel's runtime
dependencies, console scripts and embedded README are unchanged; a new
`dataplex` extra, also included in `all`, adds
`google-cloud-dataplex>=2.12.0` (#613). Around the wheel: the checked-in
UDF and continuous query SQL under `deploy/` follows the same error rule
(#625, #627); a TypeScript MCP App dashboard prototype lands in
`dashboards/mcp_app/` with its own CI workflow (#635), and Dependabot
bumps ten of its npm packages (#642–#645, #647–#651, #653) and
`react-router` in `dashboards/web/` (#640); the Grafana efficiency trial
gets a grafana.com gallery export and two rounds of follow-ups (#592,
#598, #634); a Combined CUJ trace search and eval cost-cascade demo joins
`examples/` (#606), with four hardening follow-ups (#610, #615, #657,
#671); PyPI publishing moves to the OSS Exit Gate, and CI checks package
metadata with Twine (#590); and new tests pin the nullable-value and
error rules (#628, #629, #632, #639) and more of #655's missing-value
cases, alongside a clearer `_content_parts` docstring and no behavior
change (#663).

### Added

- **Failure diagnosis walkthrough notebook** (#435):
  `examples/failure_diagnosis_demo.ipynb` runs the rules, two example
  benchmark checks, a scripted judge and the agreement rule on twelve
  synthetic sessions, offline. Section 7 runs it on your own rows with
  `BigQueryJudgeBackend` or an OpenAI-compatible judge; it is off by
  default. A test executes the notebook without network access.
- **LLM judge for failed sessions, and a rule that combines it with the
  failure rules** (#435 / #607). Three modules; only the judge's backend calls a
  model, and everything else is offline. See `docs/failure_diagnosis.md`.
  - `session_dossier` renders one failed session as a plain-text
    dossier: the task, the expected answer when given, how the run
    ended, every tool call with its arguments and result, and the final
    response. Steps are numbered like `rule_taxonomy`'s and map to real
    `span_id`s. Untrusted text cannot add steps or close the judge's
    `<trace_data>` tag, and long values are cut with a marker. Over
    `max_total_chars` (200,000 by default), the bodies of middle steps
    are dropped first, and every step keeps its header. The
    dossier records where each session value sits (`quotable`).
  - `failure_judge` asks a model for a label from the dossier and a
    benchmark-agnostic rubric, and accepts it only when the category is
    a G1-frozen name, the step is one the dossier can anchor, and the
    `evidence_quote` is copied verbatim from one value the session or the
    caller supplied, never from the dossier's headings or markers. A rejected
    reply is sent back once with the reason. The model is reached
    through a `JudgeBackend` that only sends prompts and returns text
    and the model id. The built-in `BigQueryJudgeBackend` runs in the
    project: `AI.GENERATE` for Gemini endpoints (a model name, a Vertex
    AI URL or a resource name), `ML.GENERATE_TEXT` for a
    `project.dataset.model` remote model. Endpoints and connections are
    validated, since BigQuery takes them only as literals. `CallableJudgeBackend` wraps
    any function for a judge outside BigQuery, with no new dependency.
    Every label records the model that answered.
  - `failure_diagnosis` accepts a label only when the rules' primary
    label and the judge name the same category, and otherwise leaves
    the session for review with both opinions (`agreed`, `disagreed`,
    `engine_only`, `judge_only`, `excluded`, `none`). It also flags a
    judge from the same model family as the agent (`same_family`, from
    the agent's `LLM_REQUEST` rows).
- **`bq-agent-sdk views create-all --dry-run` (#638 / #641, #654 / #664)** —
  previews the shared ordered view plan without creating a BigQuery
  client or changing BigQuery, and lists views skipped because they read
  denied columns; `ViewManager.plan_all_views()` returns the same plan in
  Python. Like `create_all_views()`, the plan does not render skipped
  views, and a view whose SQL fails to render is logged while the rest are
  still planned: its plan entry keeps `sql` as `None` with the failure in
  `error`, and the command lists it under `failed` (action `error` in
  `--format table`) and still exits 0.
- **`Span.is_truncated` (#593)** — `Span.from_bigquery_row()` now keeps the
  events table's `is_truncated` column, which `get_trace()` and
  `list_traces()` already selected but dropped. It is the producer's
  row-level flag: `True` when the producer marked the row as clipped (for
  example a content, attribute or metadata value over its size limit),
  and `False` when the column is false, NULL, NaN or missing. Key-based
  redaction can leave it `False`. The field is appended after the existing
  fields, so positional construction is unchanged.
- **`gm import-dataplex-glossary` (#612 / #613)** — imports a Knowledge
  Catalog (Dataplex) Business Glossary into an `ontology.yaml` through the
  read-only `dataplex.googleapis.com` v1 API. The glossary becomes a SKOS
  concept scheme and every category and term an abstract entity named
  `category_<id>` or `term_<id>`: characters outside `[A-Za-z0-9_]`
  become `_`, and names of one kind that still collide get a suffix of
  the first 8 hex digits of the ID's SHA-256, longer for the whole group
  (up to the full digest, then with a `_2`, `_3`, … counter) only if one
  of those names is taken or two of them coincide.
  Each entity keeps its resource ID in `skos:notation`, its display name
  in `skos:prefLabel` and its resource name in `dataplex:resource`, and
  category nesting becomes `skos_broader` relationships. Every category
  and term must name the glossary's own project, location and glossary
  ID, or the import fails; a parent anywhere else is kept as
  `dataplex:orphan_parent`. Projects must match exactly: a project ID and
  a project number count as one project only when `GetGlossary` answers a
  request by one form with a name in the other, or when the pair is
  passed as `map_dataplex_glossary(..., project_alias=...)`. The glossary
  name is checked before any API call (a project number or a lowercase
  project ID, optionally domain-scoped, and a lowercase location), and
  `GetGlossary` must answer with the requested glossary's resource name
  before anything is listed. A list page that reports unreachable
  locations, or a response page that can't be read, fails the import
  instead of producing a partial ontology. `-o` replaces a regular file
  atomically, resolving its directory strictly and following symlinks,
  and writes descriptor paths (`/dev/stdout`, `/dev/fd/<n>`) and other
  non-regular files directly.
  Re-importing an unchanged glossary gives byte-identical YAML, whatever
  order the API returns pages in. From Python,
  `bigquery_ontology.dataplex_glossary_importer.import_dataplex_glossary()`
  fetches and maps a glossary, and `map_dataplex_glossary()` maps records
  that were already fetched, without a network call. The new `[dataplex]`
  extra (included in `[all]`) adds `google-cloud-dataplex>=2.12.0`, which
  is imported only when the API is called. Entry links (synonyms, related
  terms and asset definitions) are not imported.

### Fixed

- Pandas `NaT`, and `NA` or `NaT` nested in JSON values, are treated as
  missing (#658). Native published rows: text columns publish NULL instead of
  `"NaT"`, and a native source row whose timestamp or session ID is `NaT` now
  fails validation like any other missing value instead of publishing
  `"NaT"`. `classify_sessions()` skips a `NaT` session ID instead of raising
  when it sorts string IDs. The shared JSON helper now writes JSON null
  instead of `"<NA>"` / `"NaT"` for these values, so `content`, content
  parts, attributes and `to_dict()` output change the same way in the native
  writer and the EvalBench adapter. Rows that contain these values serialize
  differently, so their fingerprints change: re-importing the same pandas
  data under an existing explicit `import_version` reports a fingerprint
  conflict (use a new version), and an import without one derives a new
  `import_version` instead of reporting it unchanged.
  The EvalBench adapter's `run_time` and tool timestamps, and the span and rule
  labelers, also read `NaT` as missing.
- Published native text columns use the missing-text rule: `None`, `pd.NA`,
  NaN, blank text, `"none"`, `"null"`, `"nan"` and `"<NA>"` publish as NULL;
  structured values publish as compact JSON text. `content_parts` accepts JSON
  text and sized iterables (such as lists, NumPy arrays and pandas Series),
  keeping only object parts; nullable `is_truncated` is false; and
  `classify_sessions()` skips missing session IDs (#631 / #655).
- `TraceEvent.from_bigquery_row()` and `Span.from_bigquery_row()` read
  missing `content` (NaN or a nullable NA, as well as `None`) as `{}`, and
  an `attributes` value that is neither a string nor a dict as `{}`, while
  already-decoded JSON `content` values such as booleans, numbers and
  lists are kept as before (#621 / #630, #631 / #633).
- `TraceEvent.from_bigquery_row()` and `Span.from_bigquery_row()` convert NumPy
  `content` values (for example from a DataFrame row) to Python values: arrays
  become lists, NumPy scalars become their Python value, and NumPy dates and
  durations become their text, including for nested values. Answers, replay and
  `format_output` therefore read them like decoded JSON, while a top-level NumPy
  NaN or NaT reads as missing. A nested NumPy NaN becomes `None`, so inside an
  answer it prints `null` instead of a bare `NaN`, and a NumPy floating NaN
  scalar such as `np.float64('nan')` in `response` is treated as JSON `null` so
  `final_response` can fall back to an earlier answer instead of returning `"NaN"`
  (#631 / #675).
- `TraceEvent.from_bigquery_row()` reads a null or non-string `event_type` as
  `"UNKNOWN"` and a non-string `span_id`, `parent_span_id` or `invocation_id` as
  `None`, so `SessionTrace.extract_tool_trajectory()` no longer raises on a
  nullable NA. `Span.from_bigquery_row()` reads those three IDs the same way,
  which also covers the evaluator path that builds `TraceEvent`s from spans.
  `Span.from_bigquery_row()` reads `content_parts` only from a list-like value
  (including the NumPy array a REPEATED column gives in a DataFrame) and
  otherwise as `[]`. `Span.has_error` on a directly built span with a
  non-string `event_type`, `classify_sessions()`, `label_native_run()` and the
  `NativeAgentEventsRun` completion, prompt and tool scans treat a non-string
  event type as no event type instead of raising (#621 / #630).
- `Span.from_bigquery_row()` treats a missing projected correlation ID (`None`,
  a nullable NA, NaN or an empty string) as absent and falls back to the IDs in
  `attributes`; a projected string ID still takes precedence. A null or
  non-string `event_type` now reads `"UNKNOWN"`, the same as a row without the
  column, instead of raising later in the rule taxonomy (#621 / #626).
- `TraceFilter(has_error=...)`, `ERROR_SQL_PREDICATE` /
  `NO_ERROR_SQL_PREDICATE`, the session summary queries in `insights.py`
  and `system_evaluator.py`, and the unanswered-questions query in
  `feedback.py` now use the same error definition as
  `udf_kernels.is_error_event()`: a blank or missing-text `error_message`
  (`""`, `null`, `nan` and so on, trimmed and case-insensitive) is not an
  error, and a NULL `event_type` or `status` no longer drops a row from
  both the error and the no-error filter (#623 / #624).
- The `Span.has_error`/`is_error`, `udf_kernels.is_error_event` and
  `tool_outcome`, `label_failed_session_spans`, and EvalBench
  `classify_sessions` paths no longer count or raise on nullable/non-string
  statuses. Traces and `udf_kernels.is_error_event()` also ignore blank or
  missing-text error messages. Tool outcomes give `TOOL_ERROR` precedence and
  otherwise check only status for errors. `label_failed_session_spans()` labels
  and EvalBench session classification check status only.
  Generated BigQuery Python UDF bodies match this behavior; redeploy
  existing UDFs to pick it up (#621 / #622).
- **`label_failed_session_rules()` / `collect_session_facts()` error-message
  handling (#602 / #618)** — error messages now mark terminal, model and
  tool rows as failed even when their status does not. An error on the
  deciding terminal row can produce `TB-ABORT`, and an unrecovered error on
  the final tool call of a completed run can produce `TB-UNRECOVERED`.
  Missing DataFrame values remain non-errors, and a missing nullable
  (`pd.NA`) status no longer raises (#619 / #620).
- **`final_response` no longer returns a tool call, an empty turn or an
  earlier invocation's answer (#593, #601)** — the ADK plugin logs a model
  turn as its parts joined by ` | `: `text: '...'`, `call: <tool>` and
  others, or the bare string `None` when the turn has no parts. When a run
  stopped on a tool call or an empty turn, for example at a step or call
  limit or after a malformed function call, `Trace.final_response` and
  `SessionTrace.extract_final_response()` returned that string, so
  response matching and LLM judges scored `call: run_python` or `None` as
  the agent's answer. Both accessors now share one implementation
  (#595 / #601):
  - Only the session's latest invocation is read, so an invocation that
    never answered no longer returns the previous invocation's answer. A
    nested invocation (an agent called as a tool) is part of the run, but
    its turns are not the run's answer; an AgentTool session read on its
    own (without the caller's rows) is a run of its own.
  - `AGENT_RESPONSE` rows are read as model turns too: the plugin writes
    them for a final response (its text without thoughts, or the
    arguments of a tool in `final_response_tool_names`), and BQCA
    compatibility views answer there. A non-blank `text_summary` (the
    plugin's `response_text_key`) is read first, as the plugin's own eval
    views do. `PerformanceEvaluator` now fetches `AGENT_RESPONSE` by
    default, so these rows also appear in the trace text it gives custom
    rubrics and in its replays.
  - Turns are parsed part by part. A turn that calls a tool holds no
    answer, wherever the call is; turns with no text are skipped; text
    parts are unwrapped and joined with newlines, and a text part cut by
    truncation keeps its visible text, also when the cut follows
    `' | c`. A ` | ` inside model text is kept as text unless the rest of
    the turn parses as parts. Parsing takes O(n log n) time.
  - Answers stored verbatim are returned as written, losing only a
    `text: '...'` wrapper: rows of the bundled tracing writer, and
    AGENT_COMPLETED rows without `attributes.adk` (the plugin never fills
    AGENT_COMPLETED; EvalBench imports do). `call: <x>` counts as a tool
    call only when `<x>` is a function name or empty.
  - The result is always a string or `None`: a structured response or
    completion becomes its `text_summary`, or JSON text.
  - `SessionTrace.extract_final_response()` now also unwraps
    `text: '...'`, skips usage-only turns, and reads only the
    AGENT_COMPLETED rows of that invocation, like `Trace.final_response`.
  - `TraceEvent` gains an `invocation_id` field (last, `None` by default)
    that `TraceEvent.from_bigquery_row()` fills from the row's
    `invocation_id`; `SessionTrace` reads it to find the latest
    invocation.
  - The SQL judge (`AI.GENERATE` and `ML.GENERATE_TEXT`) picks the
    final answer with the same rules, except that it reads a row whose
    whole `content` is a JSON array as holding no answer. Its regexes look
    one part ahead, so it can still split model text that itself contains
    `' | ` and a part prefix differently. The insights transcript query no
    longer computes a `final_response` column that no caller read.

### Deploy (repo side, not in the wheel)

- **Deploy SQL follows the error kernel (#623 / #625, #627)** — the
  `bqaa_is_error_event` and `bqaa_tool_outcome` bodies in
  `deploy/python_udf/register.sql` now match the UDFs that
  `udf_sql_templates.py` generates (see Fixed), so a blank or placeholder
  `error_message` is not an error and a `pd.NA` status no longer raises.
  Under `deploy/continuous_queries/`, `bigtable_dashboard.sql` and
  `session_scoring.sql` compute `is_error` with the same missing-text
  test on `error_message`, wrapped so `is_error` is never NULL, and
  `pubsub_alerting.sql` and `realtime_error_analysis.sql` select rows
  with any `_ERROR` event type (not only `TOOL_ERROR`), `status = 'ERROR'`
  or a message that is not blank or a placeholder.
  `examples/continuous_query_alerting.sql` follows, and its `medium`
  severity also covers the other `_ERROR` types.
  `tests/test_deploy_sql_parity.py` checks `register.sql` against the
  generator and runs the SQL conditions against the Python kernel.
  Deployed UDFs and continuous queries change only when they are
  redeployed from these files.

### Dashboards (repo side, not in the wheel)

- **MCP App dashboard prototype (#396 / #635)** — `dashboards/mcp_app/`
  holds a TypeScript MCP App, the first step of #396, that renders an
  interactive dashboard over the `agent_events` table inside MCP hosts
  through the MCP Apps extension, or in a browser. Its server exposes
  tools such as `show_agent_dashboard`, `query_agent_metrics`, `get_trace`
  and `list_traces` and runs its own SQL; nothing in the Python package
  changes. `.github/workflows/mcp-app-ci.yml` runs `npm ci`,
  `npm run build`, `npm run build:server` and `npm test` on pull requests
  and pushes to `main` that touch it, with no Google Cloud credentials.
  `pyproject.toml` keeps its `node_modules/` out of pyink and isort, and
  `dashboards/README.md` lists it.
- **Grafana gallery export of the efficiency trial (#592, #598, #634)** —
  `dashboards/grafana/gallery/bqaa-dashboard-efficiency-trial.gallery.json`
  is the trial dashboard exported for the grafana.com dashboard gallery
  (#566), with the BigQuery data source as an import input and no saved
  selections, hosts or credentials. `tests/test_grafana_gallery_export.py`
  diffs it against the trial and checks the sanitization, and the README
  says how to regenerate it with Grafana 12.3.4 or later. In both files,
  clicking a Recent sessions row opens that session's Trace detail in a
  new tab that keeps the org, the absolute time range and the
  percent-encoded time zone, and the agent, user, event type and session
  dropdowns leave out blank values, so a first load starts on All
  (#596 / #598, #599 / #634). `.gitignore` keeps raw exports in
  `gallery/` untracked.

### Examples (repo side, not in the wheel)

- **Combined CUJ trace search and eval cost-cascade demo (#606)** —
  `examples/combined_cuj_trace_search_demo/` runs an ADK agent whose
  events the BigQuery Agent Analytics plugin logs, compresses each turn's
  trajectory without an LLM call before indexing, builds a BigQuery
  search index and `AI.EMBED` embeddings for `AI.SEARCH`, routes each
  query by cost (rules first, then a model) to keyword, semantic or hybrid
  search, checks candidate contradictions with `AI.GENERATE`, groups
  failure patterns in SQL into a balanced `EvalSuite`, and renders an HTML
  showcase. Its notebook runs offline or against live BigQuery, and
  `setup.sh`, `run_e2e_demo.sh` and `reset.sh` drive it.
- **Combined CUJ demo hardening (#608 / #610, #614 / #615, #616 / #657,
  #660 / #671)** —
  the demo redacts secrets in trace text (key-value pairs, embedded
  JSON, credential URLs, cookies and PEM blocks) before it indexes,
  renders or sends that text to a model, and fails closed when input
  exceeds its parsing limits. It checks that it owns `agent_events`
  before the plugin writes to it, creates missing tables atomically with
  its `bqaa_demo` label, cleans up only staging tables it reserved, and
  loads them with `CREATE_NEVER` and `WRITE_EMPTY`, so an expired
  reservation fails instead of being recreated. Runs are scoped to the
  given sessions or manifest and fail before any query when that scope is
  empty, and table IDs may contain hyphens, spaces and Unicode characters
  (up to 1,024 UTF-8 bytes). #671 adds truncated PEM keys (short tail
  lines and partial `-----END` footers) and bare JWTs to the redaction,
  and normalizes duplicate keys in embedded JSON objects up to 128 KiB
  (from 16 KiB). The table-ID check now lives in
  `analytics/table_guard.py`, shared by `run_live_demo.py`,
  `seed_scale_benchmark.py` and `reset.sh` (which fails closed if it
  cannot load it), and the showcase falls back to `eval_turns` when
  `eval_turns_table` is not a valid table ID.

### CI, tests and build locks (repo side, not in the wheel)

- **PyPI publishing through the OSS Exit Gate (#590)** — `release.yml` no
  longer uploads to PyPI from GitHub Actions. On a published `v*` release,
  its `pypi`-environment job checks PyPI for the version (an identical
  upload is skipped, a different one fails), stages the built
  distributions in the OSS Exit Gate's Artifact Registry repository with
  keyless Workload Identity Federation, and uploads a manifest that names
  `bigquery-agent-analytics` and the version; the Exit Gate then
  publishes to PyPI. TestPyPI still gets a direct upload, on release
  events only. Twine comes from the hash-pinned
  `.github/workflows/twine-requirements.lock` and is installed before any
  credential is minted, and the Cloud SDK version is pinned. A manual
  `workflow_dispatch` run is a dry run unless `dry_run` is turned off: it
  builds, checks the version against `tag` (by default `v` plus the
  `pyproject.toml` version), authenticates, and looks the version up on
  PyPI and in staging without staging or uploading anything. CI's build
  job and the release workflow's build and PyPI jobs run
  `twine check --strict`, and `tests/test_release_workflow.py` covers the
  workflow offline.
- **Tests for the nullable-value and error rules (#628, #629, #632,
  #639)** — `tests/test_span_taxonomy.py` pins the direct error anchor
  past a nullable-status row (#628) and covers nullable event types
  before the first prompt in the native-event scans (#639);
  `tests/test_udf_sql_generation.py` runs the plain UDF parity cases
  without pandas or NumPy, with the `pd.NA` and NumPy cases in their own
  tests (#629); and `tests/test_deploy_sql_parity.py` checks the `_ERROR`
  suffix rule with more error types and that `register.sql` declares each
  UDF once (#632). No library code changes.
- **More tests for #655's missing-value rules (#658 / #663)** —
  `tests/test_native_events_writer.py` adds the missing-text values
  `"none"`, `"null"`, `"nan"`, `"NULL"` and whitespace-only text,
  `content_parts` given as JSON text, a tuple or a list (non-object
  elements are dropped), and `is_truncated` text (`"true"` and `"TRUE"`
  read as true, `"1"` and `"yes"` as false); and
  `tests/test_evalbench_importer.py` runs the `classify_sessions()`
  missing-session-ID test over `pd.NA`, NaN, `None`, `"null"`, `"<NA>"`
  and whitespace. The only library change is the `_content_parts`
  docstring in `native_events.py`, which now says that JSON (or
  Python-literal) text is decoded first, that only sized iterables are
  read (a generator or a zero-dimensional array gives `[]`) and that
  non-object elements are dropped. No behavior changes.
- **MCP App dashboard lock bumps (#642–#645, #647–#651, #653)** — in
  `dashboards/mcp_app/package.json` and `package-lock.json`,
  `@modelcontextprotocol/sdk` 1.30.0 → 1.32.2, `zod` 3.25.76 → 4.6.7 (a
  major version) and the dev dependency `vite` 8.2.0 → 8.4.0; in
  `package-lock.json` only, the indirect `body-parser` 2.3.0 → 2.4.0,
  `cross-spawn` 7.0.6 → 7.1.2, `fast-uri` 3.1.5 → 3.1.9, `ip-address`
  10.4.0 → 10.7.7, `@hono/node-server` 2.1.0 → 2.1.11, `hono` 4.13.0 →
  4.13.23 and `proxy-addr` 2.0.7 → 2.0.8.
- **Web dashboard lock bump (#640)** — `react-router` 8.3.0 → 8.5.1 in
  `dashboards/web/package.json` and `package-lock.json`.

## [0.7.0] - 2026-11-13

### Release highlights

A minor release: it adds public API, and `create_all_views()` and
`bq-agent-sdk views create-all` now deploy four more views (see Added and
Changed). In the wheel: `EvaluationReport` returns its failed and passed
session rows (#581); four ADK 2.0 cross-event views join
`compaction_windows` (#587); `Client.insights()` calls the configured
model instead of a fixed `gemini-2.5-flash` in its Gemini API steps, so a
client or run that names another Gemini API model can get different
output at a different cost (#580); and `OntologyRuntime` follows the SKOS
edges that `gm import-owl` writes as relationships and counts
`skos:topConceptOf` as scheme membership (#579). No exported name,
signature or serialized field is removed or renamed, and the wheel's
runtime dependencies, extras, console scripts and embedded README are
unchanged. Around the wheel: the Power BI report gets a working theme and
buttons, readability changes and a drill-through page (#583), and its
validator closes five gaps and its README a stale count (#586); a
CodeMender pull request scan joins CI and skips its scan until its
secrets are set (#585); SDK.md shows how to query
`attributes.custom_metadata` (#589); notebooks and docs link to the
GoogleCloudPlatform repository (#588); the separately released tracing
plugin's docs point to the Plugins repository (#575) and its package
drops three unused imports (#584); and the planning notes that #580 added
are removed (#582).

### Added

- **Failed and passed session rows on `EvaluationReport` (#581)** —
  `failed_session_scores` and `passed_session_scores` return the
  `SessionScore` rows of `session_scores` that failed or passed, in report
  order. After `client.evaluate(...)`, a caller no longer has to filter
  `session_scores` by hand. `failed_sessions` and `passed_sessions` stay
  integer counts. The new properties are read-only and not serialized, so
  `model_dump()`, CLI `--format json`, Remote Function replies and the
  report's JSON schema are unchanged. The rows are the `session_scores`
  objects themselves, not copies, and SDK.md's batch evaluation section
  shows them. Closes #576.
- **Agent transfer chains view (#213 / #587)** — `ViewManager` and the
  `views` CLI deploy `agent_transfer_chains`: one row per
  `AGENT_TRANSFER` with `from_agent`, `to_agent`, the event `timestamp`
  and `span_id` under the full telemetry identity
  (`attributes.adk.app_name`, `user_id`, `session_id` and
  `invocation_id`). Pre-2.0 rows, incomplete identities and transfers
  missing either agent are excluded. To follow a chain, order an
  invocation's rows by `timestamp`; the view has no hop index.
- **Branch fan-out view (#214 / #587)** — `ViewManager` and the `views`
  CLI deploy `branch_fanout`: `distinct_branch_count` per invocation under
  the full telemetry identity, counted over rows written from an ADK Event
  (those with `attributes.adk.source_event_id`). An invocation whose Event
  rows carry no branch gets a `0` row rather than none.
- **Scope cardinality view (#217 / #587)** — `ViewManager` and the
  `views` CLI deploy `scope_cardinality`: per invocation and `scope_kind`
  (`unscoped` when the Event had no scope), `distinct_scope_count`,
  `source_event_count` (distinct ADK Events, the volume measure) and a
  diagnostic `row_count`, over rows written from an ADK Event.
- **Workflow invocations view (#212 / #587)** — `ViewManager` and the
  `views` CLI deploy `workflow_invocations`: one row per workflow node
  path and invocation with its run ID, a `parent_path` derived from
  `node.path` (NULL for a root node), the parent's run ID when the parent
  wrote a row in the same invocation, first and last event times, and
  source Event and row counts. Rows outside a workflow (empty `node.path`)
  are excluded.

### Changed

- **`create_all_views()` and `views create-all` deploy the four new views
  (#587)** — after the per-event views and `compaction_windows`, they also
  run `CREATE OR REPLACE VIEW` for `adk_agent_transfer_chains`,
  `adk_branch_fanout`, `adk_scope_cardinality` and
  `adk_workflow_invocations` (`<view_prefix><key>` with another prefix),
  which replaces any view of the same name in the dataset. The returned
  dict and the command's output gain the four keys, and
  `available_cross_event_views` lists five. With
  `denied_columns=["attributes"]` (`--denied-column=attributes`) all five
  cross-event views are skipped with a warning, since each reads
  `attributes.adk.app_name`; with `denied_columns=["content"]`,
  `compaction_windows` and `agent_transfer_chains` are. Like
  `compaction_windows`, `branch_fanout`, `scope_cardinality` and
  `workflow_invocations` have no event `timestamp` column, so a query
  through them reads every partition of the events table and fails on a
  table that sets `require_partition_filter`; `agent_transfer_chains`
  keeps `timestamp`. Existing per-event view SQL is unchanged. To deploy
  only some views, call `create_view()` or `views create` for each.

### Fixed

- **Insights uses the configured model instead of a fixed
  `gemini-2.5-flash` (#580)** — `Client.insights()` and
  `insights_async()` called the Gemini API with a fixed
  `gemini-2.5-flash` for the analysis prompts (seven by default), the
  executive summary and the facet fallback that runs when AI.GENERATE and
  ML.GENERATE_TEXT fail, whatever `Client(endpoint=...)` or
  `insights(text_model=...)` named, so in a location that does not serve
  `gemini-2.5-flash` those steps failed with 404 NOT_FOUND; AI.GENERATE
  facet extraction also ignored `text_model`. Those Gemini API steps now
  call the first of `text_model` and `endpoint` that names a Gemini API
  model (a model name, or an `https://` endpoint URL whose path names a
  model under `/models/`), else `DEFAULT_ENDPOINT` (`gemini-2.5-flash`).
  Facet extraction in BigQuery uses `text_model`, else `endpoint`:
  AI.GENERATE names it, and a BigQuery ML reference
  (`project.dataset.model`) goes straight to ML.GENERATE_TEXT instead of
  first trying AI.GENERATE with the endpoint. A BigQuery ML reference
  names no Gemini API model, so as `text_model` it controls only
  ML.GENERATE_TEXT. A `text_model` that is neither a string nor `None`,
  or a non-string client `endpoint`, raises `TypeError` before any query.
  **Upgrade note:** a default client, a client whose `endpoint` is a
  BigQuery ML reference or an endpoint URL whose path names no model, and
  `bq-agent-sdk insights` (which has no `--endpoint` option) still call
  `gemini-2.5-flash` in the Gemini API steps. When `text_model` or
  `endpoint` names another Gemini API model, those steps now run on, and
  are billed for, the first such model (`text_model` before `endpoint`),
  so report text and the cost of a run can change. Any `text_model` also
  takes the endpoint's place in facet extraction. The BigQuery Remote
  Function's `insights` operation follows the `endpoint` in its
  `userDefinedContext` or `BQ_AGENT_ENDPOINT` once it is redeployed from
  this release. To keep `gemini-2.5-flash` for the Gemini API steps, pass
  `text_model="gemini-2.5-flash"`; facet extraction then uses it too.
  Closes #577.
- **`OntologyRuntime` SKOS traversal and `topConceptOf` parity (#579)** —
  `gm import-owl` writes SKOS hierarchy and association edges as
  `skos_broader` and `skos_related` relationships, but `broader()`,
  `narrower()` and `related()` read only `skos:*` entity annotations, so
  on an imported taxonomy they returned `()` for every concept.
  `broader()` now also reads other entities' `skos:narrower` annotations,
  `narrower()` reads the entity's own `skos:narrower` annotation, and both
  read `skos_broader` and `skos_narrower` relationships (colon forms too),
  so for declared entities `narrower()` is the exact inverse of
  `broader()`; `related()` also reads `skos_related` relationships at
  either endpoint. `schemes_for()` and `in_scheme()` count
  `skos:topConceptOf` as membership, as the concept-index emission
  already did. **Upgrade note:** these accessors can return more than
  before, de-duplicated in first-seen order; `narrower()` returns `()` for
  a name the ontology does not declare (it used to list the entities
  whose `skos:broader` named it); and `labels_for()`, `notations_for()`
  and `notation_for()` skip blank SKOS label and notation values.
  Traversal is still one hop, and no signature or return type changes.
  `docs/ontology_runtime_reader.md` lists the edge sources.

### Plugins and tracing producer (released separately, not in this wheel)

The tracing plugin source under `plugins/` and
`bigquery-agent-analytics-tracing` under `producers/` ship on
`tracing-vX.Y.Z` tags; no tracing tag includes these changes yet (the
latest is `tracing-v0.1.0`).

- **Plugin doc pointers after the marketplace move (#575)** — the tracing
  plugin's `MARKETPLACE.md` names the `bqaa-tracing` catalog in
  GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins as the canonical
  install and the release tarball as the fallback, with the official
  marketplace listing still a separate, pending submission; its README
  and the `/bqaa-setup` command doc name that catalog and the
  `bigquery-agent-analytics-mod` plugin's new home. Repo side, the
  pointer README left in the mod's old folder sends readers of this
  repository's former marketplace to its local migration steps and labels
  the Plugins repository's `MIGRATION.md` for the moves it covers.
  `tests/test_plugin_doc_pointers.py` checks these pointers.
- **Unused imports in the tracing package (#584)** — `subprocess` from
  `otlp/preflight.py`, `dataclass` from `otlp/writer.py` and `Any` from
  `otlp/verify.py`; no function, class or signature changes.

### Dashboards (repo side, not in the wheel)

- **Power BI report: theme, buttons, readability and drill-through
  (#583)** — `report.json` names the registered theme resource
  (`BQAA.json`), so the report draws the BQAA palette instead of Power
  BI's default; navigation buttons render pink with white text instead of
  a grey outline; and latency cards show exact milliseconds (`4,512`, not
  `4.5K`). Chart titles are dark, 12 pt and bold, bars carry data labels,
  Tool Calls Over Time and both latency trends are line charts, area
  charts start at zero, and KPI cards stack the "vs previous period"
  callout under the value. The Agent, User ID, Trace ID and Span ID
  slicers get a search box, the eight main report pages get a Reset
  filters button, and the Trace Inspector table grows to 16 columns
  (adding the session, model, tool names, tokens, LLM latency, tool
  latency for completed and for failed calls, and the error message).
  Date, agent, user and tool name values drill through to Trace Details,
  a page hidden in view mode with the same table, the synced slicers and
  a Back button in place of Reset filters, because clearing the slicers
  does not clear drill-through filters. Every change goes through the
  generator; the 37-chart, 50-measure, 8-page parity lock and the oracle
  lock are unchanged, and the README documents differences D15–D17 and
  updates D5 and D12. Its screenshots predate these changes.
- **Power BI validator gaps (#586)** — `validate_pbip.py` now fails when
  `pages.json`, a `page.json` or `report.json` is missing instead of
  passing the checks that need it; rejects a `showBlankAs` label on a
  card, a bundled file that differs from its committed file or has none,
  a visual type that differs from `spec/report_visuals.yaml`, and a
  missing slicer search box, title style, bar data label, zero-based area
  axis, exact latency format or stacked KPI callout; and pins the Reset
  filters and Back labels and the drill-through page's name and
  parameters. The README's synced slicer count goes from 40 to 45.

### Documentation

- **Querying `attributes.custom_metadata` (#589)** — SDK.md's producer
  snippet sets `custom_metadata_allowlist=["team", "citation_metadata",
  "a2a:*"]`, and a new subsection reads allowlisted keys in BigQuery:
  unquoted JSONPath for identifier keys, double-quoted path segments for
  keys with `:` or `.`, and `JSON_QUERY` for nested values. It separates
  top-level plugin attributes such as `$.model_version`, the built-in
  `a2a:*` capture under `attributes.a2a_metadata`, and allowlisted keys
  under `attributes.custom_metadata`. The producer side ships in
  `google-adk>=2.4.0`.
- **Links to the GoogleCloudPlatform repository (#588)** — the Colab,
  GitHub, Vertex AI Workbench and BigQuery Studio badges and the clone and
  install commands in 11 notebooks under `examples/`, and links in two
  docs, pointed at the precursor personal repository; they now point at
  GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK, except one historical
  issue link that is now labeled as the precursor's, and a regression test
  fails on any new link to the old repository. Closes #503.
- **Planning notes removed (#582)** — the `intent/`, `spec/` and `plan/`
  notes that #580 added are deleted; nothing in the wheel changes.

### CI, tests and build locks (repo side, not in the wheel)

- **CodeMender pull request scan (#585)** —
  `.github/workflows/codemender.yml` scans each pull request into `main`
  from a branch of this repository (`cm find --diff` against the base
  branch), uploads the SARIF report to code scanning (category
  `codemender`) and fails on a `CRITICAL` or `HIGH` finding; a manual run
  scans the branch's last commit. It authenticates with Workload Identity
  Federation from three repository secrets and, until all three are set,
  skips the scan with a notice and passes. It is separate from `ci.yml`'s
  required checks, does not run for fork or Dependabot pull requests, and
  downloads the latest stable CLI without a version pin or checksum.
  `scripts/codemender_pre_commit.sh` is an opt-in pre-commit hook that
  scans staged changes. Closes #578.
- **ADK 2.0 workflow fixture and view harness (#218 / #587)** —
  `tests/fixtures/adk2_workflow_events.json`, a 17-row ADK 2.0 workflow,
  and `tests/cross_event_view_harness.py`, which runs a cross-event view's
  SQL in SQLite, back the view tests: every registered cross-event view
  must return full-identity rows from the fixture and none from pre-2.0 or
  callback-only rows.

## [0.6.2] - 2026-11-05

### Release highlights

A patch release. In the wheel: a security audit closes SQL injection
paths through configuration values. Drift and deep analysis check their
events table and their project and dataset IDs (#539); `Client` checks
`project_id` and `dataset_id` on construction and on every assignment,
and the judge escapes its endpoint and connection (#540); insights and
the AI/ML integration classes escape their endpoints and check their IDs
(#541); and table names, the remaining endpoints and the numeric
generation options are checked, escaped or coerced everywhere else
(#542). Valid identifiers, endpoints and names render byte for byte as
before, numeric options are normalized (`0` becomes `0.0`), and labels
with an apostrophe now parse. Identifier and numeric values that fail the
checks raise `ValueError` before the query is sent, other failures while
the query is built (a non-string endpoint) also reach the caller, and a
few inputs that used to work are refused, notably a wildcard events table
for drift and deep analysis (see Security and Fixed). Seven modules lose
an unused logger (#545). No exported or documented name, public
signature or console script changes, and the wheel's runtime
dependencies are unchanged; the `dev` extra now needs `jsonschema>=4.18`
(#567). Around the wheel: the `bqaa-tracing` plugin marketplace moved to
GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins (#573), with the
coding-agent mod that joined it here in this cycle (#538) and that mod's
sanitizer and docs updates (#546, #553, #555, #556); the dashboard
folders are consolidated under `dashboards/` (#548); a Power BI port of
the dashboard (#567) and a Grafana efficiency-trial dashboard (#572)
land; the BQCA Looker Studio template gets report-wide unique column IDs
(#558, #562), synced to the live template on 2026-11-01 with signed
capture tooling (#561, #563, #569); the separately released tracing
plugin and package keep the working directory off `sys.path` (#557,
#560), honor `BQAA_TRACE_ENABLED=TRUE` (#543) and survive malformed
numeric settings (#549); the README and the producer docs point to the
Plugins repository (#568), and other docs are corrected (#544, #551);
and CI makes the BQCA sync-generation gate a required check that is
ready for a merge queue (#564, #565), drops the hash-lock drift job
(#552), loses dead code (#554) and bumps `vite` in the web dashboard
(#537).

### Security

- **Drift and deep analysis check their events table, project and dataset
  (#539)** — `compute_drift()` has checked its golden table since 0.6.1,
  but it formatted the production (events) table into
  ``FROM `{project}.{dataset}.{table}` `` unchecked.
  `Client.drift_detection()` and `drift_detection_async()` fill that table
  from their `dataset=` override, else the client's `table_id`, so a
  backtick in either closed the quoted path, and the rest ran as SQL with
  the application's BigQuery credentials (the audit forged production
  questions with a `UNION`). The events table must now be one table name,
  by the golden table's rule (Unicode letters, marks and numbers,
  connectors such as `_`, dashes and spaces), and `compute_drift()` and
  `compute_question_distribution()`, which `deep_analysis()` and
  `deep_analysis_async()` call, also check the project ID and the dataset
  ID (ASCII letters, digits and `_`) before any query. A wildcard events
  table such as `agent_events_*` is refused here, as a wildcard golden
  table has been since 0.6.1: consolidate sharded tables into one table
  in the client's dataset first. `bq-agent-sdk drift` prints the error
  and exits 2.
- **`Client` checks its project and dataset IDs (#540)** — `project_id`
  and `dataset_id` are now properties whose setters run the check, so it
  covers the constructor, which assigns both before table auto-detection
  or schema verification queries `INFORMATION_SCHEMA`, and every later
  assignment; a refused assignment keeps the current value. A project ID
  is a lowercase letter, then lowercase letters, digits or `-`, not
  ending in `-`, optionally after a domain and a colon
  (`example.com:my-project`); a dataset ID is ASCII letters, digits, `_`
  and `-`, without `--`. The Python API, the CLI, the BigQuery remote
  function and the streaming-evaluation worker all build their client
  this way, and the remote function answers HTTP 400 for a bad
  `userDefinedContext` once it is redeployed from this release. The same
  change escapes the AI.GENERATE judge's `endpoint` and `connection_id`
  literals and the legacy ML.GENERATE_TEXT judge's `MODEL` reference
  through a new private `evaluators._escape_sql_quoted()`, which escapes
  backslashes, then the quote, then control characters, C-style, so a
  value can no longer add an argument to the call or end the model
  reference.
- **Insights and the AI/ML integration classes (#541)** — insights' facet
  extraction, which the remote function's `insights` operation also
  runs, escapes the client's endpoint in its AI.GENERATE literal and
  `text_model` in its `MODEL` reference. `EmbeddingSearchClient`,
  `AnomalyDetector` and `BatchEvaluator`, which never build a `Client`,
  check `project_id` and `dataset_id` with `Client`'s rules on
  construction and on assignment. Every endpoint and embedding model that
  `ai_ml_integration` quotes is escaped:
  `BatchEvaluator.evaluate_recent_sessions()`,
  `BigQueryAIClient.generate_text()` and `generate_embeddings()`, and
  `EmbeddingSearchClient.build_embeddings_index()`. A non-string endpoint
  or model, such as `embedding_endpoint=None`, now raises while the query
  is built (an `AttributeError` or `TypeError`, not a `ValueError`);
  before, the text `None` was sent, and the method logged BigQuery's
  error and returned `False`, `[]` or `""`.
- **Table names, the remaining endpoints and the numeric options
  (#542)** — tables a query reads must be one table name or one wildcard
  read (a name and a single trailing `*`, such as `agent_events_*`):
  `Client.table_id` (on construction, on assignment, and from the remote
  function's `userDefinedContext` or `BQ_AGENT_TABLE`, where a bad value
  now gets HTTP 400), the `dataset=` override of `evaluate()`,
  `evaluate_categorical()`, `insights()` and `insights_async()`,
  `AnomalyDetector.table_id`, `BatchEvaluator.table_id`, and
  `EmbeddingSearchClient.source_table` and `embeddings_table`. A
  partition decorator, a `*` anywhere else, a dot, a quote, a backslash
  or a line break raises `ValueError`. Tables a query writes must be one
  table name: `build_embeddings_index()`'s `{embeddings_table}_indexed`,
  the categorical `results_table` (checked before any query when
  `persist_results=True`), every `<view_prefix><view>` name of
  `CategoricalViewManager` and `create_categorical_views()`
  (`bq-agent-sdk categorical-views` exits 2), and the events table of
  the context graph's property-graph DDL. `ContextGraphManager` and
  `OntologyGraphManager` check their project, dataset and table like
  `Client`; `ContextGraphConfig` validates its six table names and
  `graph_name` on construction and on assignment (pydantic's
  `ValidationError`, a `ValueError`); every method's `graph_name`
  override is checked; and `get_reasoning_chain_gql()` and
  `get_causal_chain_gql()` take only a whole number as their effective
  `max_hops`, so `"5"` is refused there. Drift's semantic comparison
  (`embedding_model`), deep analysis's semantic grouping (`text_model`,
  else the client's endpoint), the context graph's two AI.GENERATE
  extractions and the ontology graph's extraction escape their endpoint
  or model reference.
  `BigQueryAIClient.generate_text()` and the categorical
  `build_ai_generate_query()` take a real number (or a finite `Decimal`)
  for `temperature` and a whole number for the token limit, and render a
  plain `float` and `int` (`0` becomes `0.0`, `512.0` becomes `512`); a
  string, numeric or not, `None`, a `bool`, NaN or an infinity raises
  `ValueError` naming the field before any query, where `generate_text()`
  used to log BigQuery's error and return `""`. `Client` and the AI/ML
  classes still accept a `-` in a dataset ID (`my-ds`); drift and deep
  analysis do not.

### Fixed

- **Labels with an apostrophe parse (#542)** — the categorical escape
  helper doubled single quotes, which GoogleSQL reads as two adjacent
  literals, a syntax error, so a category name or definition, an endpoint
  or a connection with an apostrophe broke the AI.CLASSIFY or AI.GENERATE
  query. Deep analysis's custom categories had the same problem, and a
  context-graph entity type's apostrophe ended its literal. All of them
  now go through `evaluators._escape_sql_quoted()`, which renders the
  apostrophe as `\'`.

### Changed

- **The `dev` extra needs `jsonschema>=4.18` (#567)** — up from
  `jsonschema>=4.0`, for the Power BI schema validator, which builds a
  `referencing` registry. `all` includes `dev`, so it needs the same; the
  runtime dependencies are unchanged.

### Removed

- **Unused module loggers (#545)** — `bigframes_evaluator`,
  `binding_validation`, `eval_suite`, `eval_validator`,
  `ontology_models`, `ontology_schema_compiler` and `trace` built a
  module-level `logger` they never logged through; it goes, with the
  `logging` import that only it used. No log output changes, and none of
  these names was exported or documented.
  `multi_trial_performance_evaluator.logger` stays, because `multi_trial`
  re-exports that module's names with `import *`.
- **Dead code with no callers (#554, repo side)** — `file_lock()` and
  the three imports only it used, from the tracing package's private
  `_utils` module (this ships with the next `tracing-v*` release);
  `deploy/otlp_receiver/requirements.txt`, which nothing
  reads (the receiver image installs from `requirements.lock`); and
  `MODEL_VERSION_EXPR` from `dashboards/streamlit/bqca_queries.py`.

### Plugins and tracing producer (released separately, not in this wheel)

The tracing items change `bigquery-agent-analytics-tracing` under
`producers/` and the tracing plugin source under `plugins/`, which ship
on `tracing-vX.Y.Z` tags; no tracing tag includes them yet (the latest is
`tracing-v0.1.0`). Marketplace installs get them once the served copy in
GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins is synced to such a
release.

- **The `bqaa-tracing` marketplace moved to
  GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins (#573)** — this
  repository no longer has the catalog manifest, the served copies of the
  tracing plugin and the mod, the mod's source, tests and docs, or the
  mod CI and release workflows. The catalog keeps its name and its plugin
  IDs (`bigquery-agent-analytics-tracing@bqaa-tracing` and
  `bigquery-agent-analytics-mod@bqaa-tracing`) in the Plugins
  repository, and a marketplace added from this repository gets no
  further updates: uninstall the plugins you installed from it, remove
  the `bqaa-tracing` marketplace, add
  `GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins`, and install
  them again. Before you enable the mod on an existing `agent_events`
  table (the tracing plugin's schema has no `event_id`), add an
  `event_id STRING` column with the mod's `setup.sh` or
  `ALTER TABLE ... ADD COLUMN IF NOT EXISTS event_id STRING`: without
  it, uploads succeed but the event IDs are discarded, and adding the
  column later does not recover them. The pointer README left in the
  mod's old folder here has the commands; a `MIGRATION.md` section for
  this move is still in review in the Plugins repository. The tracing
  plugin's source stays under `plugins/` as the build input for
  `tracing-v*` release archives.
- **The coding-agent mod (#538)** — `bigquery-agent-analytics-mod`, an
  early-access mod that records turns, model requests and tool calls
  in-process, joined this repository's catalog with its source, a built
  served copy, a migration guide, mod CI and a `mod-vX.Y.Z` release
  workflow, and with redaction of credentials passed as command-line
  flags (`--password=…`, `--api-key VALUE`). It moved out with the
  catalog before this release.
- **Mod sanitizer hardening (#546)** — best-effort free-text redaction
  covers more spellings of credential names in option and assignment
  lists (quoted or escaped name fragments, an escaped `=`, declared
  delimiters), and the mod README lists the known missed and extra
  redactions.
- **Mod docs (#553, #555, #556)** — the QUICKSTART and README are
  rewritten for setup and reference, the README going from 1,817 to 268
  lines (#553); aligned with the final reference, without the legacy
  tracer and migration callouts (#555); and given an `event_id` upgrade
  note before the deduplication query, pointers to `MIGRATION.md` and a
  dual-writer check in the duplicate-events troubleshooting row (#556).
  They moved with the mod.
- **The working directory stays off `sys.path` (#557, #560)** —
  security: the hook launcher, the `/bqaa-setup` wrapper and its import
  probes, and the background drainer started Python in the session's
  working directory, usually a checked-out repository, with that
  directory on `sys.path`, so a `json.py` or `sitecustomize.py` there ran
  inside the hooks, which fire on session start without a permission
  prompt and run with the user's Google credentials. Every Python process
  the plugin starts now runs its module through a `python -c` runner that
  drops the working-directory entry, on Python 3.10 too, and
  `PYTHONPATH` is rebuilt without empty entries (#557). Non-empty
  `PYTHONPATH` entries are kept as given, so `PYTHONPATH=.` or another
  relative entry can still import from the working directory; the plugin
  README and the `/bqaa-setup` doc now say so, state that the three
  integer settings refuse `5.0` and `1e3`, and note that an installed
  marketplace copy may predate these launchers (#560).
- **`BQAA_TRACE_ENABLED=TRUE` is honored, and `/bqaa-setup` reports
  dry-run (#543)** — the shell hook gate compared the flag with lowercase
  `true`, while the Python config and `/bqaa-setup` ignore case, so with
  `TRUE` or `True` the setup check said `READY` while every hook exited
  before writing a row. The gate now accepts the same spellings, with a
  POSIX `case` pattern that also works in Bash 3.2. `/bqaa-setup`
  reports `BQAA_DRY_RUN` and where dry-run events go, or that they are
  discarded when `BQAA_LOG_FILE` is set but empty, and `--json` gains
  `dry_run`, `log_file`, `log_file_is_default` and
  `log_file_is_relative`; dry-run never changes the status or the exit
  code. The OTLP receiver's and the producer build's hash locks are
  regenerated.
- **Malformed numeric settings no longer crash the hooks (#549)** — a
  numeric `BQAA_*` setting that did not parse (for example
  `BQAA_MAX_CONTENT_LENGTH=bad`) made every hook exit 1 with a traceback
  while `/bqaa-setup` said `READY`. The hooks now exit 0 with one line
  that names the setting but never its value; `/bqaa-setup` reports
  `[INVALID] BQAA_* settings`, adds `config_error` and `config_ok` to
  `--json` and exits 1; the drainer exits 1 with one line; and
  `BQAA_DRAIN_IDLE_SECONDS` and `BQAA_DRAIN_POLL_SECONDS` must be finite
  and above zero (`0` kept the drainer from going idle, and `nan` made it
  exit without draining).

### Dashboards (repo side, not in the wheel)

- **One `dashboards/` folder (#548)** — `dashboard/looker_studio/` moves
  to `dashboards/looker_studio/`, `dashboard_v2/` (the React + TypeScript
  web app) to `dashboards/web/`, and the `dashboard/` root files
  (`app.py`, `agent_analytics_dashboard.ipynb`, `requirements.txt`) to
  `dashboards/legacy_demo/`; `dashboards/streamlit/` and
  `dashboards/grafana/` stay. `dashboards/README.md` maps the dashboard
  surfaces, and the CI, Pages and external-access-staleness workflows
  use the new paths. A Vercel deployment of the web app must change its
  Root Directory from `dashboard_v2` to `dashboards/web` and deploy a
  commit that includes the move (`dashboards/web/README.md`).
- **Power BI port (#567)** — `dashboards/power_bi/` is a generated,
  text-based Power BI Project (TMDL semantic model and PBIR report) with
  the dashboard's 8 pages and 37 parity charts, and 50 DAX measures that
  match the 37 oracle SQL queries, loaded by one Import-mode BigQuery
  scan per refresh that reuses the `events_v1` SELECT list.
  `dashboards/power_bi/tools/generate_pbip.py` builds it from the Looker
  Studio contracts, with a `--check` drift gate and a reviewed
  `dashboards/power_bi/spec/oracle_lock.json` over every oracle query it
  cites, and `--output-zip` packages a pre-configured copy; a browser Web
  Configurator, published with the Pages site under `/power-bi/`,
  previews the 8 pages and downloads the same archive.
  `dashboards/power_bi/tools/validate_pbip.py` (offline schema and parity
  checks), a Fabric deploy helper and a live parity checker against the
  oracle SQL come with a README, which lists 14 intentional differences
  from Looker Studio, a user manual and a `Power BI sync check` workflow.
  Deploying and refreshing needs a Power BI Premium Per User license or a
  Fabric capacity. Six Looker Studio period-over-period oracle queries
  also return the prior-window value. The `dev` extra's new `jsonschema`
  floor is under Changed.
- **Grafana efficiency-trial dashboard (#572)** —
  `dashboards/grafana/bqaa-dashboard-efficiency-trial.json`, an
  experimental copy of `bqaa-dashboard.json` with its own uid. Its LLM
  calls query also returns `estimated_cost_usd` and `total_tokens`, which
  the Estimated cost and Total tokens stats read through the
  `-- Dashboard --` data source, so the three LLM & FinOps stats run one
  BigQuery job instead of two, and its auto-refresh picker offers only
  5m, 15m, 30m and 1h. The Grafana query sync check does not cover it
  yet.
- **BQCA Looker Studio: report-wide unique column IDs (#558, #562)** —
  the BQCA template reused generic column IDs (`met`, `dim`, `m0`, `d0`)
  across its 34 components, so in a report made with the 1-click link the
  Total, Input, Output and Thinking Tokens scorecards could all sum
  `total_tokens`. The contracts give each of the 65 column slots a
  deterministic `qt_` ID that is unique across the report, and
  `validate_contracts.py --profile bqca` rejects generic, repeated,
  hand-made or mismatched IDs and dangling references; its new
  `--live-report-textproto` audits a dump of the live template against
  the contracts (#558). It also rejects any embedded `spec` block other
  than the one the component's `chart_type` reads, where a rejected ID
  could hide (#562).
- **BQCA Looker Studio: live template sync (#561, #563, #569)** — four
  tools stage the sync without editing the live template:
  `gen_bqca_rename_map.py`, `apply_bqca_rename_map.py`, which writes a
  marked offline preview outside the repository,
  `sign_live_capture.py`, which signs a receipt of the export command's
  output with `ssh-keygen -Y sign`, and `finalize_live_sync.py`, which
  records the verification and commits the receipt only from two trusted
  captures, before and after the write-back, the later one differing
  from the preview. `validate_contracts.py` requires that committed
  receipt, from a listed signer, for a binding that records a finished
  sync, and checks that the binding's new `sync_generation` never moves
  back (#561). On 2026-11-01 (revision `1793504835696`) the live
  template got the 65 `qt_` IDs and its own data source, the binding
  recorded the signed capture, and the known-issue notes went away; the
  live template and two fresh copies render all 7 pages, and all 34
  components matched BigQuery. Reports copied before 2026-11-01 keep
  their old column IDs: re-create them from the 1-click link. Validating
  the BQCA contracts now needs OpenSSH 8.2 or later (`ssh-keygen` on
  `PATH`) (#563). Tests refuse a receipt that differs in either pinned
  digest alone (#569).

### Documentation

- **Producers and the Plugins repository (#568)** — README.md, the
  package's PyPI description, lists the coding-agent producers
  (`bigquery-agent-analytics-mod` and `bigquery-agent-analytics-tracing`
  from GoogleCloudPlatform/BigQuery-Agent-Analytics-Plugins) beside the
  ADK plugin and the LangChain / LangGraph callback handler, and the
  quickstart in `producers/README.md` installs both from that
  marketplace.
- **Docs drift (#544)** — `docs/sdk_usage_tracking.md` gives the
  `sdk_version` job label as the installed package version from
  `importlib.metadata`, made label-safe (`0-6-1`), else `unknown`; the
  package defines no `__version__`. Broken relative links in
  `examples/README.md` and `examples/agent_improvement_cycle/README.md`,
  and two anchors in `scripts/README.md` and
  `examples/context_graph/periodic_materialization/README.md`, are
  fixed, and the mod README's redaction claims are narrowed to what its
  sanitizer does, with the known gaps listed.
- **Python UDF design doc links (#551)** — 13 source links in
  `docs/python_udf_support_design.md` pointed into a developer's local
  checkout; they now use repo-relative `../src/...` paths.

### CI, tests and build locks (repo side, not in the wheel)

- **The `sync_generation` gate is required, and ready for a merge queue
  (#564, #565)** — the BQCA live-sync generation check runs in the
  required `Format check` job, with a full-history checkout, and fails
  instead of skipping when it cannot find the commit to compare with
  (#564). `ci.yml` also runs on `merge_group` (`checks_requested`), and
  the gate compares a merge group with its `base_sha` (#565); `main` has
  no merge queue yet. `tests/test_ci_workflow.py` covers both.
- **Hash-lock drift job removed (#552)** — `producers-ci.yml` no longer
  regenerates the three hash locks from PyPI on every PR and push, which
  turned every open PR red whenever PyPI published a new version of a
  locked package. Installs still use `--require-hashes` against the
  committed locks; refresh them with
  `bash deploy/otlp_receiver/regen-locks.sh`.
- **Web dashboard lock bump (#537)** — `vite` 8.1.3 → 8.3.4, a dev
  dependency, in `package.json` and `package-lock.json` (merged under
  `dashboard_v2/`, now `dashboards/web/`).

## [0.6.1] - 2026-10-20

### Release highlights

A patch release. In the wheel: `Client.drift_detection()` and
`bq-agent-sdk drift` refuse a golden table that is not one table name,
which closes an identifier injection through the BigQuery remote
function's `drift` operation (#516); the `evaluate` and `evalbench-score`
`--exit-code` gates escape the outside text they print, so session IDs,
judge replies and stored values cannot run CI workflow commands (#527);
contextual categorical rows no longer persist an unrecognized category,
which can echo the trusted judge context (#529); and unreferenced
helpers, dead stores and unused private parameters are removed (#523,
#533). Behavior changes only for the values these fixes refuse, escape or
drop (see Security and Fixed). No exported or documented name is added,
removed or renamed, and the wheel's dependencies are unchanged. Around
the wheel: BigQuery Conversational Analytics (BQCA) Prompt & Response
Logging dashboards land for Looker Studio and the self-hosted Streamlit
dashboard (#515), with the Looker Studio template moved to a copy that
has public link sharing turned on (#520) and a BQCA troubleshooting row
in its manual (#521); the `agent_improvement_cycle` example grades with
the SDK's canonical rubrics (#534), and the self-evolving demo reads its
project from the environment before asking for credentials (#525);
SDK.md and the ontology and evaluation docs are corrected against the
code (#518, #526, #528); and CI gains a weekly, report-only
mutation-testing workflow, alongside new and consolidated tests and a
`dashboard_v2` lock bump (#517, #519, #522, #524, #532, #536).

### Security

- **Drift golden tables must be one table name (#516)** —
  `compute_drift()` formats the golden table into the query's quoted
  `project.dataset.table` path, so a backtick in it ended the path. The
  BigQuery remote function's `drift` operation passes its `golden_dataset`
  param straight through, so a caller could append a `UNION` over any
  table the function's service account can read (the rows came back in
  `uncovered_questions`) or a second statement. `compute_drift()`, and
  with it `Client.drift_detection()` and `drift_detection_async()`, now
  raises `ValueError` before any query runs unless the value is one
  BigQuery table name: Unicode letters, marks and numbers, connectors
  such as `_`, dashes and spaces. A backtick, dot, backslash, line break,
  empty value or non-string is refused; `bq-agent-sdk drift` prints the
  error and exits 2, and the remote function returns a per-row `_error`
  with code `ValueError` once it is redeployed from this release. Pass a
  bare table name in the client's dataset: the client's project and
  dataset are always prefixed, and the SDK.md example now does this
  (`golden_dataset="qa_pairs_v3"`).
- **The `--exit-code` gates escape outside text in CI logs (#527)** —
  `bq-agent-sdk evaluate` and `evalbench-score` print session IDs (which
  an ADK API client can choose), LLM-judge feedback, judge-chosen metric
  names and errors that quote stored values. The GitHub Actions runner
  runs a log line as a workflow command when it starts with `::name::`
  after leading spaces or contains `##[name]` anywhere, and `\n`, `\r`
  and `\r\n` all end a line, so a session ID with a line break, or judge
  text with a `##[` marker, could run commands such as `add-mask` or
  `stop-commands`. The new private module
  `bigquery_agent_analytics._ci_log` escapes that text: a backslash (and,
  in the quoted `feedback="..."` field, a double quote) gets a backslash,
  a non-printable character becomes its Python escape (`\n`, `\x1b`), the
  `[` after `##` becomes `\x5b`, and the first `:` of a leading `::`
  becomes `\x3a`. This covers the FAIL lines' session ID, `metric=` and
  feedback snippet; the gates' `Error:` line, which now stays on one
  line; `EvaluationReport.summary()` metric names; and the `LLMAsJudge`
  "LLM judge failed" and `Client` "Evaluation failed for session"
  warnings. The report, in every `--format`, writes `##[` as `##\u005b`,
  which JSON and Python string literals decode back to `[`, so JSON
  output still decodes to the same values. Ordinary IDs, feedback and
  metric names print as before, and scores keep the raw text.

### Fixed

- **Contextual categorical rows persist only validated categories
  (#529)** — with `Client.evaluate_categorical(per_session_context=...)`
  and `CategoricalEvaluationConfig(persist_results=True)`,
  `flatten_results_to_rows()` already wrote `justification` and
  `raw_response` as `NULL` on contextual rows but passed `category`
  through. `parse_classifications()` keeps an unrecognized category
  verbatim (`passed_validation=False`, `parse_error=True`), so when the
  `AI.GENERATE` retries could not repair a row, or on the API fallback, a
  model that answered with the judge context as its category had that
  text written to the results table, although the docs say the context is
  never persisted. A contextual row now keeps `category` only when it
  matched one of the metric's categories; otherwise it is written as
  `NULL`, and `parse_error` stays set. Those rows now count under a `NULL`
  category in `categorical_daily_counts` and `categorical_hourly_counts`;
  `categorical_operational_metrics`, the returned
  `CategoricalEvaluationReport` and rows without context are unchanged.
  SDK.md lists what a contextual row stores.

### Removed

- **Unreferenced helpers, dead stores and unused private parameters
  (#523, #533)** — no behavior change. Removed module attributes:
  `_streaming_evaluation.is_launch_trigger_row` and
  `_streaming_evaluation.DEFAULT_POLL_INTERVAL_MINUTES` (the scheduler
  cadence is `POLL_SCHEDULE` in `deploy/streaming_evaluation/setup.sh`),
  `context_graph._INSERT_BIZ_NODES_QUERY`,
  `context_graph._CANDIDATES_FOR_SESSION_QUERY` and
  `materialize_window._DEFAULT_GRAPH_NAME_SENTINEL`. Dead locals go from
  `resolved_spec.resolve_from_graph_spec`,
  `bigquery_ontology.graph_ddl_compiler._resolve` and
  `bigquery_ontology.owl_importer._yaml_scalar`, and never-read
  parameters from the private `OntologyGraphManager._extract_graph_impl`
  (`use_ai_generate`), `owl_importer._extract_relationships` (`entities`)
  and `owl_importer._extract_skos_relationships` (`namespaces`), with
  every call site updated. None of these names was exported from the
  package or documented. Unused imports also go from
  `scripts/quality_report.py`, `examples/e2e_demo.py` and
  `examples/context_graph/run_agent.py`, and an unused `_HERE` from
  `examples/a2a_joint_lineage_demo/run_analyst_agent.py` (repo side).

### Dashboards (repo side, not in the wheel)

- **BQCA Prompt & Response Logging dashboards (#515)** — the Looker
  Studio template tools and the self-hosted Streamlit dashboard gain a
  surface for BigQuery Conversational Analytics Prompt & Response Logging
  tables:
  - Looker Studio (`dashboard/looker_studio/`): a `bqca` profile
    (`--profile bqca` on `hydrate_dashboard.py`, `render_template.py` and
    `render_web_config.py`) for a dedicated template without tool pages,
    with 7 pages and 34 components per `spec/bqca_chart_manifest.yaml`; a
    custom-SQL generator (`tools/gen_bqca_events_tmpl.py`) and a preflight
    query; an ADK Agents / BQCA surface toggle and a `bqca/` entry page in
    the web configurator; and `tools/validate_contracts.py`, which checks
    the template contracts. `scripts/check_external_access_staleness.py`
    and its workflow now cover both templates' external-access
    attestations, and the Pages deploy job runs only from `main`.
  - Streamlit (`dashboards/streamlit/`): a BQCA surface
    (`bqca_models.py`, `bqca_queries.py`, `bqca_charts.py`) with five
    tabs (Overview & Latency; Data Agents & Personas; Prompt, Response &
    SQL Explorer; Tokens & Embedding Suggestions; Error Attribution) over
    nine allowlisted BQCA event types. Open it from the sidebar, with
    `?profile=bqca` or with `BQAA_PROFILE`. Each BQCA query is dry-run
    first and refused above the scan cap, and its job sets
    `maximum_bytes_billed`.
  - `README.md`, the Looker Studio README and USER_MANUAL,
    `dashboards/streamlit/README.md` and the BQCA guide
    (`docs/guides/bqca-prompt-response-logging-manual.md`) document both.
- **BQCA Looker Studio template moves to a shareable copy (#520, #521)** —
  the original template's organization allows sharing only inside it, so
  every BQCA surface now points at report
  `42e79a1f-a979-4de8-911f-80d5a99543d5`, a copy whose owner turned on
  link sharing on 2026-10-09. External access is not verified yet:
  `bindings/bqca_report_template.yaml` records `link_access: PUBLIC` as
  owner-side intent, and its status stays
  `PENDING_EXTERNAL_IDENTITY_CHECK` (next check due 2026-11-08) until an
  outside account completes the copy flow. The Looker Studio
  USER_MANUAL's "This report isn't shared with you" row now gives the
  BQCA fallbacks: the self-hosted Streamlit BQCA dashboard, or the
  `--custom-sql-out` query in your own Looker Studio report (#521).

### Examples (repo side, not in the wheel)

- **`agent_improvement_cycle` uses the canonical rubrics (#482 / #534)** —
  the example's judge prompt is built from the `response_usefulness` and
  `tool_usage` metrics of
  `bigquery_agent_analytics.evaluation_rubrics.build_metrics()` instead
  of a hand-written pass/fail rubric. Judge results record both
  categories beside `pass`, and a `pass: true` verdict with any
  recognized usefulness label other than `meaningful` now counts as a
  failure. The improver agent selects failed sessions and formats their
  trajectories with `partition_trajectories()` and `format_trajectory()`
  from `scripts/skill_evolution.py`, and `examples/README.md` says how
  `agent_improvement_cycle`, `self_evolving_agent_demo` and
  `skill_evolution_lab` differ.
- **The self-evolving demo reads its project from the environment first
  (#525)** — `load_config()` in
  `examples/self_evolving_agent_demo/analytics/session_metrics.py` called
  `google.auth.default()` before reading `PROJECT_ID` /
  `GOOGLE_CLOUD_PROJECT`, then discarded its project whenever either was
  set. It now asks for Application Default Credentials only when both
  are unset, and the returned config is unchanged. Two tests pin the
  order.

### Documentation

- **`otel_spans` join recipes dedupe (#518)** — both join recipes in
  SDK.md's trace and span correlation guide read the OTLP receiver's raw
  `otel_spans` table, which the receiver writes at least once, so each
  events row that matched a replayed span came back once per copy. Each
  `spans` CTE now keeps only the newest row per `idempotency_key` (by
  `ingest_time`), the rule of the receiver's `otel_spans_dedup` view,
  after its constant timestamp filter, so partitions are still pruned.
- **SDK.md producer details (#312 / #526)** — follow-ups from the #510
  review: the legacy `attributes.source_event_id` key is only on
  `AGENT_RESPONSE` rows written from the event stream; the per-event
  views project neither `source_event_id` nor `attributes`, so
  `Span.source_event_id` is `None` on a view row (read it from the events
  table, as `get_trace()` does); `on_event_callback` also writes
  `HITL_*_REQUEST_COMPLETED` rows; the google-adk 2.8.0 note now says
  that 2.8.0 changed the span recorded by the `on_event_callback` rows of
  a root agent that is not an `LlmAgent`; and the plugin leaves
  `payload_column_denylist` columns out only of an events table it
  creates, so an existing table keeps them.
- **CLI and `gm` docs match the code (#528)** — `gm scaffold` requires
  `--project` and `--out` (the docs called `--project` optional), so the
  documented commands and the sample DDL and binding now carry the
  project; the greenfield flow passes `--ontology` to `gm compile`;
  `docs/ontology/cli.md` gives `--output` as `gm compile`'s long output
  flag (`--out` is `gm import-owl`'s); SDK.md and
  `docs/hatteras_evaluation.md` say that context calls accept
  `persist_results=True` since U5 (#380); and SDK.md's global options
  note that `categorical-views` takes `--results-table` instead of
  `--table-id` and that `views create` and `views create-all` take no
  `--location`. The ontology user manual it fixes
  (`src/bigquery_ontology/docs/user_manual.md`) is excluded from the
  wheel.

### CI, tests and build locks (repo side, not in the wheel)

- **Report-only mutation testing (#522)** — `scripts/mutation_testing.py`
  mutates `udf_kernels.py`, `system_evaluator.py` and
  `aggregate_grader.py` in a scratch copy (`pyproject.toml` is unchanged)
  and writes a Markdown and a JSON report: the mutation score per module
  and each surviving mutant. `mutation-testing.yml` runs it weekly
  (Mondays 07:30 UTC) and on demand, never on pull requests; surviving
  mutants never fail the run, and the report goes to the job summary and
  a `mutation-report` artifact. The tool is pinned in
  `scripts/requirements-mutation.txt`, not in a package extra, and
  `docs/mutation_testing.md` covers running it and triaging survivors.
- **`WeightedStrategy` rules pinned (#524)** — three tests in
  `tests/test_aggregate_grader.py`: a weighted score exactly at the
  threshold passes, all-zero weights give a failing 0.0 instead of a
  `ZeroDivisionError`, and a grader's metric scores are averaged before
  weighting.
- **Streamlit dashboard tests consolidated (#519), and six lost checks
  restored (#531 / #532)** — #519 merges the app, AppTest and chart
  suites into `tests/test_dashboards_streamlit.py`, condenses
  `tests/test_check_streamlit_queries_sync.py`, drops two unused locals
  from `scripts/check_streamlit_queries_sync.py` and points
  `streamlit-sync-check.yml` at the new files. #532 restores six checks
  that the consolidation lost: effective filters across Apply, reconnect
  and pending edits; two-value selections that survive a surface switch;
  lazy tabs; the five-series line chart; color-map wrap-around; and
  integer run IDs. Dashboard code is unchanged.
- **`dashboard_v2` lock bump (#517)** — `source-map-js` 1.2.1 → 1.2.2, an
  indirect dependency, in `dashboard_v2/package-lock.json`.
- **Browser smoke polls Chrome every 0.1 s (#536)** — `dump_dom()` in
  `browser_smoke.sh` checks the background browser every 0.1 s instead
  of every second, so a pass ends within 0.1 s of the browser exiting,
  not on the next whole second; the output deadline (450 polls) and the
  grace window (100 polls) keep their 45 s and 10 s of sleep. In CI,
  self-test fixtures 2–14 together went from a median 21.6 s to 16.0 s.
  A browser that never writes output now takes about 7 s longer to time
  out on macOS, because every poll starts a `sleep` process.

## [0.6.0] - 2026-10-08

### Release highlights

A minor release: it adds public API, and the per-event views change what
they select and which tables they deploy over (see Changed). In the wheel:
span-level OpenTelemetry correlation (#312 / #510). `Span` gains
`otel_span_id`, `otel_trace_id` and `source_event_id`; every per-event
view selects `otel_span_id` and `otel_trace_id`; and
`ViewManager(denied_columns=...)`, with a matching `--denied-column` flag
on the `views` CLI, deploys views over an events table written with the
plugin's `payload_column_denylist` (#321). Two view changes matter when
you upgrade: the event-specific columns now come two positions later, and
over an events table with no `attributes` column the per-event views
deploy only with `denied_columns=["attributes"]`. Unused imports are
dropped from 11 modules (#504). No public API is removed or renamed, and
the wheel's dependencies are unchanged. Around the wheel: an agent memory
demo built from `agent_events` (#512) and a BigQuery Conversational
Analytics (BQCA) Prompt & Response Logging starter notebook and manual
(#507) land under `examples/` and `docs/`; SDK.md gains a trace and span
correlation guide (#510) and a `compaction_windows` limitation note
(#502), and the EvalBench guide documents its `import_version` pin (#508);
two deploy scripts keep IAM-retry stderr in a private temp file (#506);
and tests, a hash lock and the tracing producer get small cleanups (#505,
#509, #513).

### Added

- **Span-level OpenTelemetry correlation (#312 / #510)** — `Span` gains
  `otel_span_id`, `otel_trace_id` and `source_event_id` after its
  existing fields, so positional construction is unchanged.
  `Span.from_bigquery_row()` reads them from same-named columns, or else
  from `attributes.otel` and `attributes.adk` (or the legacy
  `attributes.source_event_id`), ignoring non-string values in
  `attributes`; they stay `None` on rows without those columns or keys,
  and the span tree is still built from `span_id` / `parent_span_id`.
  Every per-event view also projects
  `otel_span_id` and `otel_trace_id`, which are `NULL` unless the ADK
  plugin runs with `BigQueryLoggerConfig(enable_otel_correlation=True)`
  (`google-adk>=2.4.0`).
- **`ViewManager(denied_columns=...)` (#321 / #510)** — a keyword-only
  argument for an events table written with the plugin's
  `payload_column_denylist`. Denying `attributes` drops the two
  OpenTelemetry columns, and a view whose own SQL reads a denied column
  is skipped by `create_all_views()` (with a warning) and rejected by
  `create_view()` with `ValueError` before any query runs. With
  `denied_columns=["attributes"]` the six per-event views that read
  `attributes` (`LLM_REQUEST`, `LLM_RESPONSE`, `TOOL_COMPLETED`,
  `STATE_DELTA`, `A2A_INTERACTION`, `TOOL_PAUSED`) and
  `compaction_windows` are skipped; the other 19 per-event views deploy.
  Only `content`, `content_parts`, `attributes` and `latency_ms` (exact
  case) are accepted: any other name raises `ValueError`, and a single
  string instead of a collection raises `TypeError`.
  `bq-agent-sdk views create-all` and `views create` take the same names
  as a repeatable `--denied-column` flag and exit 2 on an invalid name.

### Changed

- **Per-event views select two more columns (#312 / #510)** — every
  per-event `CREATE OR REPLACE VIEW` statement now selects the nullable
  `otel_span_id` and `otel_trace_id` between the standard headers and the
  event-specific columns. Existing columns keep their names and types,
  but the event-specific columns now come two positions later: update
  anything that reads view columns by position, such as
  `INSERT INTO ... SELECT *` from a view. Re-run `create_all_views()` to
  pick up the new columns. Over an events table without an `attributes`
  column, every per-event view now fails to deploy unless you pass
  `ViewManager(denied_columns=["attributes"])` or
  `bq-agent-sdk views create-all --denied-column=attributes`; with it,
  the same 19 per-event views deploy as before and the other six are
  skipped.

### Removed

- **Unused imports (#504)** — import lines only, in 11 modules; no logic,
  signature or exported name changes. Module attributes that existed only
  as these imports are gone: `ai_ml_integration.timedelta`,
  `eval_validator.field`, `extractor_compilation.diagnostics.Any`,
  `extractor_compilation.measurement.CompileResult` (import it from
  `extractor_compilation` or the package root), `feedback.dataclass`,
  `feedback.field`, `feedback.json`, `insights.asyncio`,
  `insights.dataclass`, `insights.json`,
  `ontology_materializer.ResolvedProperty` (defined in `resolved_spec`),
  `ontology_models.Any`, `ttl_importer.XSD` (present only with `rdflib`
  installed; use `rdflib.XSD`) and
  `bigquery_ontology.graph_ddl_compiler.PropertyBinding` (exported from
  `bigquery_ontology`). None of these names was exported from the
  package or documented.

### Examples and guides (repo side, not in the wheel)

- **Agent memory demo (#511 / #512)** — `examples/agent_memory/` reads
  three memory layers back from the `agent_events` rows that the ADK
  `BigQueryAgentAnalyticsPlugin` writes, with `Client.list_traces`:
  short-term (per-session conversations), long-term (the version history
  of ADK `user:` state, plus entities) and reasoning (one trace per
  invocation with its model turns, tool calls and outcome). It combines
  them in a `get_context()` prompt block whose lines name their source
  rows. The demo runs offline on a committed synthetic fixture, through
  the real `Client` and a fail-closed stand-in for `bigquery.Client`, or
  live with `--project-id` / `--dataset-id`. `analyst_agent.py` runs a
  live ADK data-analyst agent (`gemini-3.8-flash`) over
  `bigquery-public-data.thelook_ecommerce`; `memory_consolidation.py`
  extracts facts and entities from each logged user message with
  `AI.GENERATE` and embeds it with `AI.EMBED`, and recall ranks similar
  past tasks with `ML.DISTANCE`. The recorded run of 2026-10-07 (36
  sessions with memory and 6 without, 1,606 logged rows), a static web
  view and a narrated video are committed. Its tests in
  `tests/examples/test_agent_memory_*.py` (182 cases) run without network
  or credentials.
- **BQCA Prompt & Response Logging starter notebook and manual (#507)** —
  `examples/bqca_prompt_response_logging_customer_notebook.ipynb` and
  `docs/guides/bqca-prompt-response-logging-manual.md` evaluate BigQuery
  Conversational Analytics Prompt & Response Logging tables with this SDK,
  in eight sections: schema and Vertex AI health (`doctor()` plus an
  `AI.GENERATE` ping), a conversation explorer, sentiment and UX triage,
  question topics, semantic drift and golden-question coverage, golden Q&A
  grading, FinOps, and operational health. Two non-destructive compatibility
  views, one for the SDK and one for SQL and BI, flatten BQCA's nested
  `AGENT_RESPONSE` JSON. The notebook's SDK adapters are notebook code, not
  wheel changes, and its install cell installs
  `bigquery-agent-analytics[llm]==0.5.4` when the SDK is missing or older
  than 0.5.4. `README.md` and `examples/README.md` link both.

### Documentation

- **Trace and span correlation guide (#209, #220, #320 / #510)** — SDK.md
  documents the three correlation layers, the plugin's
  `enable_otel_correlation`, `custom_metadata_allowlist` and
  `payload_column_denylist` options, the OpenTelemetry span each plugin
  callback records, and two partition-pruned SQL recipes that join the
  events table to an `otel_spans` table.
- **`compaction_windows` partition limitation in SDK.md (#502)** — the
  view's reference section now states the known limitation recorded in
  0.5.4 (no event `timestamp` column, so no partition pruning, and a
  failure on tables that set `require_partition_filter`) and points
  time-bounded queries at the `adk_event_compactions` per-event view,
  which is not a drop-in replacement. A test ties the note to the view.
- **EvalBench drill-down `import_version` pin (#508)** —
  `docs/evalbench.md` now says that `EvalBenchSession.trace_selector()`
  also returns `import_version` and that
  `EvalBenchImportSessions.trace_filter()` sets
  `TraceFilter(import_version=...)`. The pin is redundant for imports
  converted from EvalBench source tables, but it is what isolates one
  version of a native `agent_events` import (#463).

### Security (repo side, not in the wheel)

- **IAM-retry stderr goes to a private temp file (#506)** — `_retry_iam` in
  `deploy/skill_evolution_job/deploy.sh` and
  `examples/context_graph/periodic_materialization/deploy_cloud_run_job.sh`
  wrote each IAM grant's stderr to `/tmp/_iam_err.$$`, a name another local
  user can predict: the redirect truncated the target of a symlink planted
  there, and the file was world-readable under a 022 umask. Both scripts now
  capture it in a `mktemp` file (mode 0600, random name) that is removed on
  every return path; retries are unchanged.

### CI, tests and build locks (repo side, not in the wheel)

- **Compiled-only deploy-script test stays offline (#505)** —
  `test_compiled_only_now_accepted_by_validator` shadows `python3`, `bq`
  and `gcloud` on the subprocess `PATH`, so `deploy_cloud_run_job.sh` no
  longer pip-installs from PyPI or calls BigQuery during the unit test,
  and the test now asserts that the script reached its first deploy
  step. The deploy script is unchanged.
- **Browser smoke readiness budget (#513)** — `browser_smoke.sh` reads
  its readiness budget from `SMOKE_READY_POLLS` (default 20 polls, 0.5 s
  apart, so the real check is unchanged) and rejects an invalid value
  before it starts a server or browser. The self-test's
  alive-but-unready fixture uses 4 polls, about 8 s less per self-test
  run.
- **Dead private helpers and a drifted hash lock (#509)** — removes the
  tracing producer's unused OTLP writer helper `_str` (under
  `producers/`, which ships on `tracing-v*` tags; no tracing release
  includes it yet) and an unused test helper, with no behavior change,
  and regenerates `deploy/otlp_receiver/requirements.lock` for upstream
  PyPI drift (newer pins such as `google-cloud-bigquery` 3.46.1,
  `google-auth` 2.60.0, `cryptography` 50.0.2 and OpenTelemetry 1.45.1).

## [0.5.4] - 2026-09-29

### Release highlights

A small patch release. In the wheel: a `compaction_windows` cross-event
view deploys beside the per-event views (#216 / #494); the
extractor-compilation smoke test decodes its child process's pickled
output through an allowlist, so compiled-extractor code can no longer
run code in the parent (#492); and unreferenced private helpers and
imports are removed (#490, #496). No public API is removed or renamed,
and the wheel's dependencies are unchanged. Around the wheel: the
separately released tracing producer keeps its spool, state and log
private to the user, with compatibility notes below (#499); SDK docs
and examples are corrected against the code (#493, #495); and CI,
tests and hash locks are tidied (#490, #491, #497, #500).

### Added

- **Compaction windows view (#216 / #494)** — `ViewManager` and the
  `views` CLI deploy `compaction_windows` (`adk_compaction_windows` by
  default, `<view_prefix>compaction_windows` otherwise) from the
  cross-event registry: `create_all_views()` and
  `bq-agent-sdk views create-all` now create it after the per-event
  views, and `bq-agent-sdk views create compaction_windows` creates it
  alone. It returns one row per distinct compaction range for each full
  telemetry identity (`app_name`, `user_id`, `session_id`,
  `invocation_id`), keeps fractional epoch seconds at microsecond
  precision, and excludes incomplete identities and invalid boundaries.
  Per-event view SQL is unchanged. Known limitation: the view exposes no
  event `timestamp` column, so a query through it scans the whole events
  table (no partition pruning) and fails on a table that sets
  `require_partition_filter`.

### Security

- **Smoke-test harness unpickles child output against an allowlist
  (#492)** — `run_smoke_test_in_subprocess` decodes the child process's
  pickled result with a restricted unpickler that admits only the SDK's
  extraction result and model classes (`StructuredExtractionResult`,
  `ExtractorException`, `ExtractedNode`, `ExtractedEdge`,
  `ExtractedProperty`) plus a few inert standard-library value types
  (`datetime`, `date`, `time`, `timedelta`, `timezone`, `Decimal`,
  `bytearray`). A `__reduce__` gadget in untrusted compiled-extractor
  code can no longer run in the parent process: any other global fails
  closed and is reported as a smoke-test harness failure. An extractor
  whose `ExtractedProperty.value` holds another type that pickle looks
  up by name, such as a custom class instance or a `uuid.UUID`, now
  fails the gate the same way; `str`, `int`, `float`, `bool`, `None`,
  lists, dicts and sets are unaffected.

### Removed

- **Unreferenced private helpers and incidental imports (#490, #496)** —
  #490 deletes unreferenced private helpers and unused imports from seven
  `src/` modules (59 lines), and #496 drops two unused imports from
  `system_evaluator.py`. Supported behavior is unchanged, but module
  attributes that existed only as incidental imports are gone:
  `client.CATEGORICAL_AI_GENERATE_QUERY` (import it from
  `categorical_evaluator`), `system_evaluator.strip_markdown_fences`
  (still exported from `utils` and `evaluators`),
  `system_evaluator._parse_json_from_text` (a private helper that stays
  in `utils`), `system_evaluator.udf_kernels` and
  `_streaming_evaluation.udf_kernels` (import
  `bigquery_agent_analytics.udf_kernels`),
  `ontology_schema_compiler.ResolvedEntity` / `ResolvedRelationship`
  (defined in `resolved_spec`), `insights.dc_field` (use
  `dataclasses.field`) and `trace.functools`. The deleted private
  helpers are `ontology_schema_compiler._compile_entity_schema`,
  `_compile_relationship_schema` and `ontology_runtime._first_string_value`.
  None of these names was exported from the package or documented.

### Tracing producer (released separately, not in this wheel)

- **Spool, state and log are private to the user (#499)** — this changes
  `bigquery-agent-analytics-tracing` under `producers/`, which ships on
  `tracing-vX.Y.Z` tags; no tracing release includes it yet. The spool,
  state and log now default to a per-user
  `<tempdir>/bqaa-agent-tracing-<user>/` directory created with mode
  0700 (`<user>` is the numeric uid; without `os.getuid`, a sanitized
  login name, else a per-process tag) instead of the shared
  `/tmp/bqaa-agent-tracing/` and `/tmp/bqaa-agent-tracing.log`. Spool
  and state files are created with mode 0600 and, where the platform
  supports it, opened relative to the checked directory with
  `O_NOFOLLOW`. Compatibility:
  - Spool, state and dead-letter directories, default or set through
    `BQAA_SPOOL_DIR` / `BQAA_STATE_DIR`, are refused if they are a
    symlink, are owned by another user, are group- or world-writable
    (for a directory you own, remove both write bits with
    `chmod go-w`), or sit under a parent owned by another non-root
    user. A shared directory such as `/tmp` itself is refused.
  - An explicit `BQAA_LOG_FILE` must be a regular file you own or a
    character device; `/dev/stdout`, `/dev/stderr`, `/dev/null` and
    terminals keep working. Its directory and every physical parent
    must be owned by root or by you, and a directory of yours must not
    be group- or world-writable; a missing directory is created with
    mode 0700. Symlinks leading to an existing log directory outside
    the state directory are still followed (a log inside the state
    directory gets the spool and state rules above), but a symlink at
    the log file name is refused, and in a root-owned shared directory
    such as `/tmp` a log with other hard links is refused. An existing
    log with group or other permission bits is changed to mode 0600.
  - Refusals fail closed. The drainer exits 1 without draining when its
    spool directory is refused. Hooks swallow the error and return 0;
    they try to log it, but a refused log path drops log lines silently,
    so nothing is recorded when the refused directory also holds the log
    (the default layout).
  - The drainer uploads only spool entries that are regular files you
    own; anything else is left in place and logged once per drainer run.
  - The old `/tmp` paths are no longer the defaults and queued rows are
    not migrated: drain or copy any rows you need from the old spool
    before deleting it. Explicit `BQAA_*` paths keep working when they
    pass the checks above.
  - Where a platform lacks descriptor-relative calls or `O_NOFOLLOW`,
    the checks run by path as a best effort; without `os.geteuid`, the
    ownership and permission-mode checks are skipped, and tightening an
    existing log's mode needs `os.fchmod`. None of this adds Windows
    support: the producer still imports `fcntl`.
  - The Claude Code plugin's vendored copy (`plugins/claude_code_dist`)
    is unchanged; it picks this up at the next tracing release sync.

### Documentation

- **SDK docs and examples match the code (#493, #495)** — `SDK.md` and
  the example snippets call `get_section()` with section titles, stop
  reading `.key` / `.value` from `search_memory()` entries, and pass
  `extract_response_text()` its single argument. The README counts six
  deployment surfaces, the periodic-materialization README documents the
  shipped `--backfill` mode, and the `sdk_feature` label lists name all
  19 values, including `eval-performance` and the four EvalBench labels.
  The conversational-analytics guide points at its codelab's
  `agent_analytics_demo` dataset with its own checkpoint key, and the
  docs index links the `gm scaffold` design page.

### CI and tests (repo side, not in the wheel)

- **Checked-in SDLC working notes are rejected (#490)** — six committed
  `intent.md` / `plan.md` / `spec.md` files are deleted, `.gitignore`
  lists those names, and the CI Format check fails if one is committed
  again.
- **Categorical retry tests stop sleeping (#491)** — two tests record the
  backoff instead of waiting it out, saving about four seconds per
  Python version in the CI matrix. Production retry code is unchanged.
- **Browser smoke test retries its server port (#497)** — the Looker
  Studio configurator's `browser_smoke.sh` tries up to five random
  ports, each verified with a nonce, instead of failing on the first
  collision. Runs pinned with `SMOKE_PORT` still make one attempt.

### Build locks (repo side, not in the wheel)

- **Hash locks regenerated (#500)** —
  `deploy/otlp_receiver/pip-tools.lock`,
  `deploy/otlp_receiver/requirements.lock` and
  `producers/build-requirements.lock` are replaced with CI's
  `regen-locks.sh` output to clear upstream PyPI drift. No `.in`,
  `pyproject.toml`, Dockerfile or script changes.

## [0.5.3] - 2026-09-20

### Release highlights

A small patch release. In the wheel: reads against a missing events table
now fail with `EventsTableNotFoundError`, a `NotFound` subclass that names
the table, the location and the `Client()` arguments to check (#485); the
extractor-compilation smoke gate measures its memory budget above the SDK's
own import footprint instead of failing before the candidate loads (#480);
new `streamlit` / `dashboards` extras install what the Streamlit dashboard
needs (#480); and `ViewManager` gains an empty-but-tested cross-event view
registry so ADK 2.0 analytical views can deploy beside per-event views
(#210). Around the wheel: a Streamlit agent-analytics dashboard joins
Grafana under a consolidated `dashboards/` directory (#480, #481), the
scheduled skill-evolution job gains a per-analyst timeout (#483), the
README onboarding path is corrected (#484, #485), an OKF Attested
Computation receipt spike lands under `examples/` (#479), and three demos
decouple the agent `MODEL_NAME` from a separate `JUDGE_MODEL` for SDK-side
grading (#471). No public API is removed or renamed.

### Added

- **Cross-event view deployment path on `ViewManager` (#210 / #489)** — a
  second registry, `_CROSS_EVENT_VIEW_DEFS`, sits next to `_EVENT_VIEW_DEFS`
  for analytical views that span several event types. `create_all_views()`
  and `bq-agent-sdk views create-all` deploy per-event views and then
  cross-event views in one invocation; `create_view()` / `get_view_sql()`
  / `views create` accept a key from either registry. The registry ships
  empty (the ADK 2.0 consumer views register into it as they land), so
  the deployed set and per-event SQL are unchanged.

- **`streamlit` and `dashboards` extras (#480)** —
  `pip install 'bigquery-agent-analytics[streamlit]'` pulls the Streamlit
  dashboard's dependencies (`streamlit>=1.63.0`, `plotly>=6.0.0`,
  `db-dtypes`, `pandas`, `python-dotenv`); `dashboards` is an alias for it,
  and the `all` extra now includes `dashboards`. The dashboard code itself
  lives in the repo, not the wheel (see *Dashboards* below).

### Changed

- **Package quick-start docstring (#484)** — the `bigquery_agent_analytics`
  module docstring now lists a trace with
  `client.list_traces(TraceFilter(limit=1))` instead of assuming a known
  trace id, and calls `client.insights()` with its default of 50 sessions
  (pass `config=InsightsConfig(max_sessions=...)` to change it). README
  Quick Start updated to match.

### Fixed

- **README onboarding and `EventsTableNotFoundError` (#485)** — the
  Prerequisites link to the retired `contributing/extensions` exporter
  (404) is replaced by a "How this fits together" block naming both
  producers (the ADK plugin and the LangChain/LangGraph callback) and this
  SDK as the consumer; the Quick Start passes `table_id="agent_events"`
  and `location="US"` explicitly instead of assuming the defaults. Reads
  in `get_trace()` and `list_traces()` that hit a missing table now raise
  `EventsTableNotFoundError` (a `NotFound` subclass, exported at the
  package top level) naming the fully qualified table and the location and
  saying which constructor arguments to check, and the schema-verification
  warning names the table, the exception type and the same fix, so the
  swallowed warning is no longer the only signal.
- **Extractor smoke-gate memory cap counts the candidate, not the SDK
  (#480)** — `run_smoke_test_in_subprocess(memory_limit_mb=...)` applied
  `RLIMIT_AS` as an absolute ceiling before the child imported the trusted
  SDK harness, so in environments where `google-cloud-bigquery` pulls in
  pandas / pyarrow / numpy the import baseline alone could exhaust the
  budget and fail the gate with `MemoryError` before the candidate
  extractor loaded. The child now imports the harness first and applies
  `memory_limit_mb` as headroom above its current address space (read from
  `/proc/self/statm` on Linux, where `RLIMIT_AS` is enforced); when the
  baseline cannot be read it falls back to the previous absolute cap.

### Dashboards (repo side, not in the wheel)

- **Streamlit agent analytics dashboard (#480)** — `dashboards/streamlit/`
  is a Python-native alternative to the Grafana dashboard, backed by the
  same typed views and filter semantics, with scan-cap guardrails and query
  caching. Install with the `streamlit` extra and configure through
  `dashboards/streamlit/.env`. `scripts/check_streamlit_queries_sync.py`
  guards its queries against drift.
- **Grafana moves under `dashboards/` (#481)** — `grafana/` is now
  `dashboards/grafana/` (dashboard JSON, queries and `run_local.py`), and
  `scripts/check_grafana_queries_sync.py` follows it. Update any local
  scripts or bookmarks that pointed at the old top-level path.

### Deploy (repo side, not in the wheel)

- **`ANALYST_TIMEOUT_S` for the scheduled skill-evolution job** — the job
  now binds the engine's per-analyst timeout (default `600` seconds, `0`
  disables it) and passes it to `evolve_skill`, so one hung analyst —
  typically a host `error_analyst` hook stuck on its own tool calls —
  hands its slot to the next queued analyst instead of stalling the
  fleet into the Cloud Run task timeout. A malformed or negative value
  fails the run rather than silently reverting to the default.
- **The skill-evolution job stops feature-detecting its engine** — the
  image bakes `scripts/` from the checkout `deploy.sh` runs in, so the
  engine always carries the #395 host hooks. `engine.supported_kwargs` /
  `engine.evolve_skill_compat` and the secondary `error_analyst` gate in
  `evolve.py` are gone (callers use the engine's `evolve_skill`
  directly), and `deploy.sh --scripts-dir`, which existed to bake a
  different branch's engine, is removed. Host hooks still degrade
  gracefully: no `error_analyst` hook means single-pass analysts, no
  `score` hook means size-based candidate selection.

### Examples

- **Judge model decoupled from agent `MODEL_NAME` (#471 / #488)** —
  `examples/e2e_demo.py`, `examples/context_graph_adcp_demo.ipynb`, and
  `examples/nba_agent_trace_analysis_notebook.ipynb` now take a separate
  env-overridable `JUDGE_MODEL` for all SDK-side LLM usage (`Client`
  endpoint, `ContextGraphConfig` endpoint, `LLMAsJudge` model,
  `PerformanceEvaluator` `llm_judge_model`) while `LlmAgent(model=MODEL_NAME)`
  is unchanged. Startup output prints both roles. `examples/README.md`
  documents that the judge is independent of the agent by default and names
  the silent SDK fallback (`gemini-2.5-flash`).

- **OKF result-bound receipt spike (#479)** —
  `examples/okf_attested_computation/`: one OKF v0.2 §10 Attested
  Computation is approved by a trusted broker, executed under the caller's
  own BigQuery delegation, and independently verified by a separate code
  path before a deterministic consumer releases the number. Spike,
  example-only, synthetic fixture; not a production receipt service. The
  #474 observer (`examples/okf_bqaa_adapter`) is untouched.

### Documentation

- **README onboarding (#484, #485)** — the Prerequisites section gains a
  "How this fits together" block naming both producers and this SDK as the
  consumer, and the Quick Start passes `table_id` and `location`
  explicitly; see the *Fixed* entry above for the matching error.

## [0.5.2] - 2026-09-05

### Release highlights

An EvalBench-centred wheel update and a reorganised evaluation API. The
wheel gains the versioned EvalBench import pipeline — immutable
`(job_id, import_version)` snapshots with the W0.4 failed-session contract,
the version-pinned `evalbench_failed_sessions` view, `bq-agent-sdk
evalbench-score`, and the native `agent_events` snapshot writer that needs
no EvalBench tables at all — plus the failure taxonomy frozen at G1 v0.1.0
(`failure_taxonomy`) and its span-level localisation layer
(`span_taxonomy`, persisted on the native snapshot with
`--span-labels-table`). Evaluation is unified behind `PerformanceEvaluator`
with compatibility aliases for every existing evaluator name (#123), and
the canonical rubrics gain metric factories and an opt-in policy-compliance
scorecard (#91). Around the wheel: `scripts/skill_evolution.py` grows
host-integration hooks and auditable patch provenance (#395, #477) with a
scheduled Cloud Run Job wrapper (#472), and the AgentForensics Week 0 gates
are frozen and the preregistration sealed (#435) — **the six-week clock has
still not started**.

### Added

- **Canonical metric factories and opt-in policy scorecard (#91)** — four
  public factories exported from the SDK and `evaluation_rubrics`:
  `response_usefulness_metric`, `task_grounding_metric`,
  `policy_compliance_metric`, and `three_pillar_scorecard_metrics`.
  Usefulness and grounding come from the same canonical interpreter
  `quality_report` uses (with `scope_context` / `has_scope` forwarded, so
  scope adds `declined` to usefulness); the new opt-in `policy_compliance`
  rubric (`compliant` / `violation`) covers confidentiality, data
  minimization, and requested redaction or masking across international
  PII identifiers — a model-judged checklist, not legal certification.
- **Span-level G1 labels persisted on the native snapshot (#469, parent
  #435)** — the existing `bq-agent-sdk evalbench-native-import` command
  gains a thin `--span-labels-table` flag (no new command family): when
  set, the #466 localization layer's labels for every failed session are
  published as BQAA-owned rows via
  `NativeAgentEventsRun.to_span_label_rows` / `_publish_span_labels`,
  reusing `label_native_run` under the frozen
  `EvalScorePolicy({"goal_completion": 1.0})` gate — resolved as the ONE
  effective policy the manifest `view_policy` and the failed-sessions
  view also record, so the session denominator and the span rows can
  never disagree. Opting in is durable: the dataset's
  `evalbench_span_bindings` registry (fixed name, one row per job)
  records the span table, the resolved policy, and the synchronized
  manifest `generation_id`, and every later native publish of a bound
  job re-resolves the same policy and re-synchronizes the span rows — or
  fails closed before the denominator advances — so an ordinary call can
  neither drop the committed gate nor leave stale span rows behind. Rows
  are keyed by the `(job_id, import_version)` pin plus the exact
  manifest `generation_id` they were synchronized under (checked, with
  the canonical `view_policy`, inside the lock-serialized replace
  transaction that also upserts the binding), and a companion
  `<span-labels-table>_pinned` view is pinned to that exact generation
  with a rendered latest-generation guard, so any base/span skew (for
  example a span sync that fails after a changed-source `replace`
  committed) yields an empty view instead of stale labels joined onto
  the new session snapshot. The widget-stock anchor
  holds: `eval_id` `7e352c34` / `span_id` `b7ad6b7169203331` /
  `target_kind` `gap_after_span` with the three frozen G1 names
  (`task/planning`, `finalization`, `tool blockers`); session-level
  `failed_sessions` + G1 stays the denominator. Publication fails closed
  without a real `span_id` (no synthetic span identifiers), identity
  stays the frozen first-8 `eval_id` with the full session id on
  collision, **the six-week clock has still NOT started**, tests are
  offline fixture tests only, and the `evalbench-import` adapter (#97)
  stays. The registry boundary is hardened end to end: the publish-side
  re-validation is driven by private structured binding state rendered
  into two fixed, parameterized predicates — `materialize` exposes no
  SQL-string hook, and any non-structured argument is rejected before
  anything runs — the unchanged-path policy recommit runs as its own
  import-lock-claiming transaction so it serializes against the
  span-binding transaction instead of racing it from a mutually stale
  snapshot, and the span sync rejects, before any row or binding DML, a
  span table already bound to another job, so a losing concurrent job
  stays unbound and simply retries with its own table.
- **Span-G1 e2e team demo (#466, parent #435)** — new
  `examples/evalbench_span_g1_e2e.sh --fixture` (speaker notes
  `examples/evalbench_span_g1_e2e.md`, offline tests
  `tests/test_evalbench_span_g1_e2e.py`) narrates the `span_taxonomy`
  library below on the widget-stock silence session `7e352c34` as a
  six-act presenter story: session-level `failed_sessions` + G1 stays
  the denominator, and span-level G1 localizes all three tripped frozen
  categories onto the real native `AGENT_STARTING` span
  `b7ad6b7169203331` (`target_kind="gap_after_span"`), shown as
  `label_native_run` / `label_failed_session_spans` sample JSON — no new
  CLI, no EvalBench source tables, no live BigQuery, `--fixture` argv
  only (anything else exits 2), and **the six-week clock has still NOT
  started**. Consolidates the native-import setup from #465 into these
  speaker notes and the frozen-category JSON from #462 into the existing
  `evalbench_mvp_e2e` walkthrough.
- **EvalBench CLI discoverability (#435)** — `bq-agent-sdk --help` lists
  `evalbench-import`, `evalbench-failed-sessions`, and `evalbench-score`;
  the installed `bq-agent-sdk` console script (`pyproject.toml`
  `[project.scripts]`) is the surface after `pip install`. Tests pin the
  help listing, the command registry, and the console-script mapping.
- **Week 0 preregistration sealed (#435, PR #473)** — adopts the v4
  freeze-candidate as the sealed plan of record
  (`docs/week0_preregistration.md` and
  `examples/fixtures/week0_real_preregistration.json`, `sealed: true`,
  `freeze_candidate: false`, `clock_started: false`, sealed 2026-09-02 by
  the D4 consumer). Fills the three numbers the freeze-candidate still
  left as placeholders: the value gate is **≥50%** of completed,
  non-investigator-adjudicated counterfactual investigations (applied to
  completed investigations only if volume slips); the noisy-small-n
  localization rule **fails** the gate when the point estimate clears but
  the 95% CI spans zero (no localization, no uplift claim, week-6 judgment
  may not override); and there is **no separate absolute hit@1 floor**
  (the paired CI lower bound >0 and +10pp point uplift stay the hit@1
  gates). Every other floor is unchanged from v4, partner / D4 / G1 stay
  frozen, `tests/test_week0_real_freeze.py` pins the sealed values, and
  **the six-week clock has still NOT started** — it starts only when the
  first Week 1 snapshot job is kicked.
- **Span-level G1 taxonomy on `span_id` (#466, parent #435)** — new
  `bigquery_agent_analytics.span_taxonomy` localizes the G1-frozen failure
  categories of a *failed* session onto the span where the failure is
  observable, as `(trace_id, span_id, failure_category, evidence,
  confidence)` rows (`SpanFailureLabel.as_tuple()`).
  `label_failed_session_spans` takes one session's native
  `agent_events`-shaped rows plus the landed three-flag verdict;
  `label_native_run` covers every failed session of a
  `NativeAgentEventsRun` offline. Session-level `failed_sessions` + G1
  stays the denominator (this layer never classifies, only localizes),
  the taxonomy stays frozen at v0.1.0 — only the three mechanically
  emittable frozen names (`task/planning`, `finalization`, `tool
  blockers`) are accepted at construction; the other five frozen names
  and any non-frozen string are rejected — and `eval_id` keeps the frozen
  first-8-with-full-id-on-collision identity so span labels join the
  session-level contract. No synthetic span identifiers: the silence case
  targets the last existing span with `target_kind="gap_after_span"`
  (the widget-stock session `7e352c34` localizes to its `AGENT_STARTING`
  span with evidence that no `TOOL_STARTING` / `check_inventory` /
  `AGENT_COMPLETED` followed), a raw `status=ERROR` row is targeted
  directly by `tool blockers` (end-of-trace claims stay anchored to the
  last real span, so mid-stream errors never yield false silence
  evidence), and rows without a `span_id` fail closed. Missing-tool
  evidence comes only from the completed sibling that asked the same
  prompt, never from a run-wide pool, and labels carry no turn index (the
  #429 conversation coordinate has no importable package mapping yet, and
  a lookalike ordinal would fork it). Pure and deterministic — no
  BigQuery, no LLM judge, offline fixture tests only, and **the six-week
  clock has still NOT started**.
- **Native `agent_events` snapshot writer — the EvalBench-adapter exit ramp
  (#463, parent #435)** — new
  `bigquery_agent_analytics.native_events.NativeAgentEventsRun` (and thin
  CLI `bq-agent-sdk evalbench-native-import`) starts from production ADK
  `agent_events` rows and publishes the same BQAA-owned contract
  `EvalBenchRun.materialize` produces — an immutable
  `(job_id, import_version)` snapshot (events + deterministic
  `goal_completion` scores + manifest with the `view_policy` pin) plus the
  `failed_sessions` view pinned to the latest successful publication —
  with **no EvalBench `configs`/`results`/`scores` tables anywhere in the
  path**. Identity stays joinable (scenario id = first eight characters of
  the ADK session id, full id on collision; event/score rows keep the real
  `session_id`), scores are derived from the session alone (1.0 iff
  `AGENT_COMPLETED` — *completed*, not *passed*; only the
  `EvalScorePolicy` gate decides passed), and failed sessions carry the
  frozen G1 v0.1.0 names — the widget-stock silence session `7e352c34`
  yields `task/planning`, `finalization`, `tool blockers`. The
  `evalbench-import` adapter (#97) stays as an optional on-ramp, the
  production `agent_events` table is never written (reserved-name guard),
  and **the six-week clock has still NOT started**. Offline fixture tests
  only; no live BigQuery.
- **REAL Week 0 freeze: partner, D4 boundary, G1 taxonomy v0.1 (#435)** —
  the Week 0 gates are frozen for real, distinct from the EXAMPLE pack
  below (which stays illustrative). `docs/week0_partner.md` records the
  real pilot partner — Google Cloud BigQuery Agent Analytics (this SDK),
  piloting the ADK `support_agent` traces as EvalBench job
  `mvp-e2e-real-traces`; SANA-adjacent, not a SANA fork and not a named
  collaboration with SANA authors, not duplicating LakeQA/KramaBench.
  `docs/week0_d4_memo.md` lands the fail-closed D4 boundary for exactly
  this pilot's datasets with one named report consumer (Hai-Yuan Cao) and
  a text-only grants policy (no IAM API calls); fixtures/synthetic runs
  validate ingestion, taxonomy mechanics, and stability ONLY and never
  produce a Part II funding recommendation. `docs/week0_g1_taxonomy.md`
  documents the G1 freeze (below) and `docs/week0_preregistration.md`
  copies the v4 floors as the freeze-candidate. Machine-readable copies in
  `examples/fixtures/week0_real_*.json` (`example: false`,
  `clock_started: false`), guarded by `tests/test_week0_real_freeze.py`.
  **The six-week clock has NOT started**: it starts only when the first
  Week 1 snapshot job is kicked, not at merge of this freeze.
- **EXAMPLE Week 0 scenario pack (#435 slice 10)** — new
  `examples/evalbench_week0_full_idea.md` / `.sh --fixture` walk all five
  Week 0 human gates of `docs/agentforensics_mvp_plan.md` (partner + SANA
  relationship, runtime + route, pilot-benchmark rubric, D4 boundary memo,
  preregistration) as one concrete story on the widget-stock failed session,
  ending in the mechanical `taxonomy_categories` row and an EXAMPLE mapping
  onto SANA-seeded names in `examples/fixtures/week0_example_*.json`.
  Offline only (no BigQuery, no network) and entirely illustrative: not a
  freeze, `g1_frozen` stays false, the six-week clock has not started, no
  real partner is named, and `src/` is untouched — Week 0 remains
  human-gated.
- **Failed-session rows carry scaffold taxonomy categories (#435 slice 9)**
  — `failed_sessions()` / `bq-agent-sdk evalbench-failed-sessions` now
  attach `taxonomy_categories` to each session row: `EvalBenchSession`
  exposes it as a property computed from the row's three mechanical flags
  via `failure_taxonomy.categorize_failed_session`, and `to_dict()` (what
  the CLI JSON/text output serializes) includes it as a list. All-flags-false
  rows (`--include-passed`) emit `[]` — no invented `unknown` bucket. Pure
  Python over the flags already returned; no extra BigQuery work, and still
  NOT the G1 taxonomy (ids stay the unfrozen flag names).
- **Mechanical failure-taxonomy scaffold (#435 slice 8)** — new
  `failure_taxonomy` module: a versioned scaffold config
  (`taxonomy_version: 0.0.0-scaffold`, `g1_frozen: false`) in the #431
  `{"metrics": [...]}` schema shape whose one core metric carries the three
  mechanical categories of the landed failed-session contract
  (`process_failed` / `missing_completion` / `score_failed`), an empty D2
  `dialects` slot (per-benchmark extension categories on the same core), and
  a pure `categorize_failed_session()` that maps one failed-session row
  (dict or `SessionVerdict`) to the tripped categories — no BigQuery, no
  LLM, no network. NOT the G1 taxonomy: names are unfrozen and the six-week
  clock has not started.
- **EvalBench MVP e2e demo tells one session's story (#435 slice 5, #97)**
  — the `--fixture` walkthrough of `examples/evalbench_mvp_e2e.sh` now
  follows `support_agent` session `7e352c34` ("How many widgets are in
  stock?", never answered; trace stops after `AGENT_STARTING`) through
  import → its one `failed_sessions` row → score, ending on the punchline
  `goal_completion=0.0`, instead of touring CLI flags; fixture defaults are
  job `mvp-e2e-real-traces` / 7 scenarios, matching the `--synth` run.
- **AgentForensics MVP plan of record (#435)** — `docs/agentforensics_mvp_plan.md`
  lands the FINAL v4 execution plan: Week 0 pre-clock gate, the six-week MVP
  table with preregistered exit criteria, labeler ledger, staged Part II, and
  standing invariants. Docs only; Week-0 items stay human-gated.
- **EvalBench MVP end-to-end demo (#435 slice 5, #97)** —
  `examples/evalbench_mvp_e2e.sh` walks `bq-agent-sdk evalbench-import` →
  `evalbench-failed-sessions` → `evalbench-score` in order on one
  EvalBench job, printing a banner per step; `--fixture` (or
  `EVALBENCH_FIXTURE=1`) prints annotated sample output for all three
  steps without calling BigQuery so the demo is recordable and CI-safe,
  and live mode calls the three CLIs from `BQ_AGENT_*` / `EVALBENCH_*`
  environment variables. `--synth` (or `EVALBENCH_SYNTH=1`) is live mode
  without an EvalBench run: step 0 runs the new
  `examples/evalbench_synth_from_traces.py`, which folds a real BQAA
  `agent_events` table into EvalBench-shaped `configs`/`results`/`scores`
  tables (one scenario per trace, grouped on the full
  `(session_id, user_id, root_agent_name)` identity taken as exact strings
  — whitespace kept, `NULL` distinct from `""` — with percent-escaped,
  collision-proof scenario ids when session ids are reused; prompts and
  `LLM_RESPONSE` / `AGENT_COMPLETED` responses are the real trace text,
  never invented; `goal_completion` = 1.0 when the trace reached
  `AGENT_COMPLETED`, else 0.0; every source/target name is validated as a
  plain identifier before any SQL is built), then steps 1–3 run on that job
  with the demo's default dataset names. Walkthrough in
  `examples/evalbench_mvp_e2e.md`; `tests/test_evalbench_mvp_e2e.py` runs
  the fixture path and the offline `--synth` guards, and
  `tests/test_evalbench_synth_from_traces.py` checks the synthesizer's
  mapping in memory and round-trips its rows through
  `EvalBenchRun.to_agent_event_rows` / `to_score_rows`. A source trace
  that reached `AGENT_COMPLETED` with a non-tool `status=ERROR` /
  `error_message` is written with the importer-recognized `results.error`
  field (alongside `error_message` for provenance), so it imports as
  `status=ERROR` and stays `process_failed` in `failed_sessions`;
  `returncode` / `goal_completion` remain tied to completion only. No CLI
  or Python library behavior changes; `examples/evalbench_score_gate.sh`
  stays the CI gate.
- **EvalBench LLM-judge scoring of one import version (#435 slice 3, #97)**
  — new `bq-agent-sdk evalbench-score` command: a thin wrapper over the
  existing `Client.evaluate` + `LLMAsJudge` (`correctness` |
  `hallucination` | `sentiment`, `--threshold`, `--strict`, `--exit-code`
  with the same exit codes and `FAIL` lines as `evaluate`) that points the
  client at the mirror events table and scores exactly one published
  version of `--job-id` — the latest successful import unless
  `--import-version` pins one. `evalbench.import_sessions()` resolves the
  version from the manifest and lists its session identities;
  `EvalBenchImportSessions.trace_filter()` renders them as
  `TraceFilter(experiment_id=job_id, session_ids=..., limit=...)`, so the
  version pin reaches `Client.evaluate` without changing it. The report's
  `details.evalbench` names the scored job, version, table, and pinned
  session count. Reference in `docs/evalbench.md`; CI gate example in
  `examples/evalbench_score_gate.sh`.
- **EvalBench failed-session view and version-pinned consumer (#435, slice 2)**
  — `EvalBenchRun.materialize()` now keeps an `evalbench_failed_sessions`
  view in the target dataset pinned (as literals) to the job's latest
  successful import, so SQL consumers never scan another `import_version`;
  `failed_sessions()` / `bq-agent-sdk evalbench-failed-sessions` list the
  failed sessions of exactly one published version, resolving the version
  from the manifest before reading events, and each row's versioned
  `session_id`/`trace_id` (`EvalBenchSession.trace_selector()`) drills into
  `Client.get_session_trace` without mixing versions. `failed_sessions_sql()`
  accepts `job_id=`/`import_version=` to render the pin as literals. The
  gate and generation are committed manifest state: every publish mints
  an opaque `generation_id` (caller-supplied `imported_at` may repeat and
  is not the generation) and records the score policy as `view_policy`,
  a same-version `unchanged` re-import that adds, changes, or drops the
  policy commits it to the row it found under a new generation, and the
  view is always rendered from the latest manifest row. The view's pin
  comment names the generation and the rendered policy, and ownership is
  proven by re-rendering the definition from the committed manifest row
  and comparing byte-for-byte (a copied pin over other SQL, an edited or
  reformatted managed view, or a canonical rendering of the current
  generation under a gate the manifest does not record, is refused, never
  replaced). The view is written with create-if-absent plus
  ETag-conditional replace after re-reading the view and latest manifest,
  so concurrent imports cannot overwrite a newer pin or attach an older
  caller's policy to a newer generation.
- **EvalBench versioned snapshots and failed-session contract (#435, slice 1; #97)**
  — `EvalBenchRun.materialize()` publishes one immutable, versioned import
  of an EvalBench job into BQAA-owned tables — `evalbench_agent_events`
  (`agent_events` columns plus `job_id`, `import_version`),
  `evalbench_scores_imported`, and `evalbench_import_manifest` — and never
  writes the ADK plugin's production `agent_events` table (that name is
  rejected before any BigQuery call). Rows are loaded into per-import
  staging tables and published by a single multi-statement transaction
  keyed on `(job_id, import_version)`, with the manifest re-checked inside
  the transaction and a lock sentinel so two first-time imports of the same
  version cannot both commit. The W0.4 failed-session contract lands with
  it: `returncode == 0` means the scenario *completed*, not *passed*;
  non-zero or non-numeric `returncode`, usable `stderr`, and `*_error`
  columns surface as `status = 'ERROR'` plus `error_message` on the
  terminal row, never as a clean `OK`. CLI: `bq-agent-sdk
  evalbench-import`. Reference in `docs/evalbench.md`.

### Changed

- **Evaluator API unification (#123)** — `PerformanceEvaluator` is the
  one entry point for deterministic trajectory/response checks, one-sided
  LLM judging, and side-by-side reference comparisons; every existing
  evaluator name remains a compatibility alias.
  - `PerformanceEvaluator` now supports one-sided judging and side-by-side
    comparisons, including deterministic trajectory and response checks.
  - Deterministic metrics and shared report models live in `system_evaluator`;
    trial aggregation lives in `multi_trial_performance_evaluator` and
    `aggregate_grader`. Existing evaluator names remain compatibility aliases.
  - `LLMAsJudge` keeps its factories, custom criteria API, and existing
    `Client.evaluate` execution order: BigQuery `AI.GENERATE`, then BQML
    `ML.GENERATE_TEXT`, then Gemini API fallback. Configured BigQuery endpoints,
    connections, and execution/fallback metadata remain supported. The API
    fallback uses bounded concurrency and preserves per-session failures.
  - `PerformanceEvaluator` provides opt-in API-only judging with bounded
    concurrency. Existing `LLMAsJudge` callers retain their BigQuery path.
  - The deprecated BigQuery `AI.GENERATE` and `ML.GENERATE_TEXT` SQL helpers remain
    in `evaluators` for compatibility. `PerformanceEvaluator` uses the Gemini API;
    it does not execute those SQL templates.

- **`failure_taxonomy` frozen at G1 v0.1.0 (#435)** — the scaffold era
  ends: `taxonomy_version` is `0.1.0` and `g1_frozen` is `true`. The
  frozen vocabulary (`FROZEN_CATEGORY_NAMES`, also exported as
  `CORE_CATEGORY_IDS`) is the SANA-neighborhood seven plus `unknown` —
  `task/planning`, `wrong source`, `execution/computation`,
  `incomplete evidence`, `turn-waste`, `finalization`, `tool blockers`,
  `unknown` — replacing the three flag ids, which live on as the mapper's
  input contract `MECHANICAL_FLAGS`. `categorize_failed_session` now
  returns frozen names in frozen order (`missing_completion` →
  `finalization`, `process_failed` → `tool blockers`, `score_failed` →
  `task/planning`; all flags false still returns `()`, never `unknown`),
  so `EvalBenchSession.taxonomy_categories` and the
  `evalbench-failed-sessions` CLI output carry frozen names. The config
  accessor is renamed `taxonomy_config()`; `scaffold_taxonomy_config()`
  remains as a compatibility wrapper returning the same frozen config.
  Assignment stays mechanical until the labeler study; the six-week clock
  has not started.

### Skill evolution (repo side, not in the wheel)

- **Auditable skill-evolution host contract (#397)** —
  `scripts/skill_evolution.py` now declares its supported integration surface
  with `__all__` and documents the additive quality-report session contract;
  incompatible session-schema changes must be recorded here. The host analyst
  contract also marks user corrections as hypotheses that require tool
  verification. Evolution patch artifacts now include `source: builtin|host`
  for every quality-gated patch, so runs using `error_analyst_fn` can be audited
  without changing the existing `collect_patches() -> list[str]` API.
- **Skill-evolution host integration hooks (#395)** — `scripts/skill_evolution.py`
  gains three additive seams so a host can adopt the engine instead of
  forking it: `error_analyst_fn` (a host-supplied analyst for failure
  trajectories; success trajectories keep the built-in one),
  `incumbent_score` (reuse an already-measured base-skill score instead of
  re-measuring), and richer trajectory context for the analyst. Existing
  callers are unchanged.

### Deploy (repo side, not in the wheel)

- **Scheduled skill-evolution Cloud Run Job (#472)** —
  `deploy/skill_evolution_job/` wraps `scripts/skill_evolution.py` in an
  agentic orchestrator (ADK agent + tools) that any agent repo can run on a
  weekly Cloud Scheduler cron: quality report from BigQuery `agent_events`
  → bottleneck analysis → candidate evolution → publish gate → GitHub PR.
  Ships the job package, `Dockerfile`, `deploy.sh` (job + scheduler +
  least-privilege IAM), an example agent registry, offline tests, and the
  user guide `docs/guides/scheduled-skill-evolution.md`.

### Examples

- **Live ADK+BQAA observe trace → derived OKF adapter (#474)** —
  `examples/okf_bqaa_adapter/`: a real ADK observe agent writes
  retrieve/receipt-shaped rows through `BigQueryAgentAnalyticsPlugin`, and a
  Python port of observe + adapt + computeIdentities (`okf-bqaa-adapter:v0`)
  derives identities from the committed live fixtures with fail-closed
  `lookup(context_ref)`. Derived demo only; no catalog or Dataplex writes.

### Infrastructure

- `dashboard_v2` dependency bump: browserslist 4.28.2 → 4.28.9 (#476).

## [0.5.1] - 2026-08-29

### Release highlights

An evaluation-focused wheel update and a rebuilt dashboard entrance. The
wheel gains the EvalBench BigQuery run reader
(`bigquery_agent_analytics.evalbench`), the canonical evaluation rubrics
(`bigquery_agent_analytics.evaluation_rubrics`), and the golden Q&A
matching producer (`bigquery_agent_analytics.golden_matching`), plus a CLI
judge-feedback escaping fix. The published Looker Studio configurator (repo/live-template
side) collapses its three identifier fields into a single fully qualified
table-ID input, and the template's external accessibility is now an
attested, monitored contract after a real external-user failure (#445).

### Added

- **EvalBench BigQuery run reader (#444)** — new
  `bigquery_agent_analytics.evalbench` module: reads EvalBench evaluation
  runs from BigQuery and maps imported runs onto BQAA traces, with
  corrected imported-trace semantics. Reference doc in `docs/evalbench.md`.
- **Canonical evaluation rubrics in core (#430, #431)** — new
  `bigquery_agent_analytics.evaluation_rubrics` module extracts the
  canonical 8-metric rubric data (response usefulness with the
  scope-conditional declined category, task grounding, correctness, tool
  usage, specificity, scope compliance, first-time-right, failure
  attribution) and the interpreter (`builtin_metric_config()`,
  `build_metrics()`) from `quality_report`, which now consumes them.
  Rubric reference doc in `docs/evaluation_rubrics.md`.
- **Golden Q&A matching in core (#428, #432)** — new
  `bigquery_agent_analytics.golden_matching` module, the producer side of
  answer-key grounding whose consumer landed in #378: `embed_texts()`
  (L2-normalised vectors with bounded 429/503 retry),
  `DEFAULT_GOLDEN_THRESHOLD` (0.92), and `match_golden_qa()` mapping
  session questions to golden expected answers and out-of-scope decline
  notes ready for `evaluate_categorical(per_session_context=...)` —
  extracted verbatim from `quality_report`, which now consumes it, with
  the three names exported at the package top level.

### Fixed

- **CLI: LLM judge feedback rendering (#438)** — judge feedback quotes are
  escaped and the max-length cap is applied correctly.
- **Examples (#426, #427)** — the Colab notebook authenticates before
  creating the BigQuery client, and the context-graph example reads
  `BQ_LOCATION` with a discoverable dataset location.

### Dashboard (repo and live-template side, not in the wheel)

- **Single fully-qualified table-ID entrance (#448, #449)** — the
  configurator's three identifier fields collapse into one
  `project.dataset.table` input (superseding #403's separate-fields
  decision while keeping its per-segment diagnostics): a five-state
  fail-closed field machine, whole-field vs segment-level error classes
  with sentinel collisions gating Ready, an explicit Enter activation
  bridge (repeat/IME-safe), billing-gated actionability, paste takeover for
  every supported form, and unchanged three-parameter setup links and
  Linking API URLs. The browser smoke re-anchors on a runtime
  app-initialized marker with a live-state snapshot and nine negative
  fixtures.
- **BigQuery Console table links accepted (#424)** — pasting a Console
  table URL fills the configurator; unambiguous single-table workspaces on
  both supported hosts parse, everything else fails closed.
- **External template access is an attested contract (#445, #446)** — after
  an external user hit the terminal "This report isn't shared with you"
  dialog, `bindings/report_template.yaml` gains a two-control
  `external_access_verification` attestation (Permissions API link-role
  read with the `datastudio.readonly` scope; dated external-identity copy
  canary scoped by identity class), a durable `known_live_issues` record,
  an evidence-consistent status contract enforced by tests, and a weekly
  staleness workflow (`external-access-staleness.yml`) that opens a
  tracking issue when the canary is overdue. All user-facing docs now name
  the terminal dialog and stop advising users to wait it out.
- **End-user manual (#425)** — `dashboard/looker_studio/USER_MANUAL.md`:
  prerequisites, three-step setup, page guide, troubleshooting.

### Grafana

- **Metric correctness and scan bounds (#373 follow-ups, #433)** — LLM
  calls are counted per distinct trace/span (streaming chunks no longer
  overcount), every public-demo query enforces a strict half-open 72-hour
  window per table scan, and the sync lint gains block-comment stripping,
  foreign-table-path detection, and negative regression tests.
- **One-command local run (#421, #422)** — from checkout to a rendering
  dashboard against a local fixture dataset.

### Documentation

- LangSmith re-export guidance corrected and the 24-hour ingest window
  documented (#423); thinking-token accounting clarified (#441); BigQuery
  concept-index semantics clarified (#439); time-series point-marker
  requirement recorded (#437).

### Infrastructure

- CI pins `pyink<26` so the Format check tracks the style the repository
  is actually formatted in (#447).

## [0.5.0] - 2026-08-11

### Release highlights

Two new export/observability surfaces and a rebuilt dashboard first-run
experience. The wheel gains the BigQuery-to-LangSmith export connector
(`bqaa export langsmith`) and the native Grafana integration; the published
Looker Studio dashboard (repo/live-template side, tracked in #404) now
defaults to one rolling 90-day report-level date control across all eight
pages, ships a trust-hardened configurator, and is guarded by a
browser-level CI gate.

### Added

- **BigQuery-to-LangSmith export connector (#410, #414)** — new
  `bigquery_agent_analytics.export` subpackage plus the `bqaa export
  langsmith` CLI: dumps BQAA `agent_events` rows to a LangSmith project,
  schema/row-content agnostic, with bounded batching and structured error
  handling. Verified against a real LangSmith project.
- **Native Grafana dashboard integration (#339, #373).**
- **Skill-evolution lab on the shared-table, server-side path (#360 U6)** —
  the two disclosed demo workarounds are removed now that #358/#359 have
  landed: the lab writes every pass to one shared `agent_events` table
  (rows labeled `custom_tags {run, slice}`, with reused held-out session ids
  separated by the identity-safe selectors) and judges server-side with each
  session's matched golden expected answer as identity-bound per-session
  context. Scoring is bounded by app + exact run/slice labels + a 24h window
  + a 500-row cap, and `quality_report`'s trajectory fetch now preserves
  those CLI bounds when delegating to `TraceFilter`. The committed
  `sample_run/` is a fresh recording of this end-to-end path (provenance in
  `sample_run/PROVENANCE.md`). This closes the #358/#359 release-notes arc:
  the example now exercises the shared-table, server-side contract end to
  end.

### Changed (dashboard, repo/live-template side — issue #404)

- **Configurator accepts a pasted fully qualified table ID (#403, #405)** —
  `project.dataset.table` (plus backticked, legacy-colon, and
  trailing-punctuation forms) pastes into any field and distributes across
  all three, with paste-immediate and change-committed semantics that never
  hijack hand-typing. Community contribution.
- **First-run trust cluster (#398, #399, #400, #408)** — the create flow
  sets a measured ~10-second provisioning expectation before and at the
  click, step 02 mirrors the real "Review data access" dialog (exact SQL
  linked, Owner's-Credentials mode explained), and the page moved to a
  WCAG-AA-verified Google Cloud palette in both themes. The recurring
  dialog comparison is a durable "Configurator release checks" contract.
- **Rolling 90-day report-level date range (#401, #417)** — one date
  control now applies to and persists across all eight report pages,
  including the Trace Inspector, replacing the 365-day page-scoped
  defaults; republished under the full nine-method publication gate with
  re-dated attestations, a validated 1280 px minimum viewport, and a
  recorded bytes-billed measurement.
- **Browser-level configurator CI gate (#407)** — headless-Chrome smoke
  check with instrumented page-error detection, nonce-verified server
  ownership, honored browser exit status, and five negative fixtures, all
  enforced through the required test matrix (a Node-only suite cannot see
  browser-fatal failures).

### Fixed

- **Lock generation converges again under pip 26.2 (#412)** and GitHub
  Actions workflows hardened for the zizmor policy (#411); `nanoid`
  upgraded past its advisory (#413).

### Decisions

- **Conversational Analytics over `agent_events` (#402, #409, #416)** —
  decision framework plus a completed authenticated evaluation: the
  first-party BigQuery data agent shared to Data Studio (B1) is selected
  (both stage-1 shapes scored 6/6; no first-party mandatory failure), and
  implementation is handed off to #418. Dashboard usage attribution is
  tracked as evidence-gated backlog in #415.

## [0.4.1] - 2026-07-30

_Section cut retroactively: the `v0.4.1` tag (2026-07-30) shipped these
entries, but the changelog section was not carved out of Unreleased at
release time._

### Added

- **Identity-safe singular trace resolution (#359)** — `TraceIdentity`,
  `TraceScope`, `TraceSelector`, `ResolvedTraceSelector`, and
  `AmbiguousSessionError` distinguish a reusable conversation `session_id`
  across users, root agents, experiments, and exact custom-label payloads.
  `Client.get_session_trace()` now resolves candidates without a newest-wins
  fallback; `Client.get_trace_by_selector()` accepts a retry-ready candidate
  selector. Scalar pins distinguish unpinned, SQL `NULL`, and string values,
  and canonical `scope_signature` values make subset/superset label scopes
  distinct. `allow_mixed_scope=True` is an explicit single-identity escape
  hatch and reports its included scopes through `Trace.scope_coverage`.
- **Identity-safe secondary surfaces** — GQL reconstruction, flat fallback,
  `BigQueryTraceEvaluator`, CLI `get-trace`, Remote Function `analyze`, the
  self-monitoring agent example, and quality/latency reports now use the shared
  selector contract. CLI JSON and Remote Function errors expose structured,
  exact retry selectors; human-readable ambiguity messages remain redacted.
  Reports retain colliding rows when score attribution is available, fail
  closed rather than attaching a legacy session-only score to one candidate,
  and render resolved identity plus exact scope (or mixed-scope coverage) in
  text, Markdown, and JSON.
- **Identity-bound categorical judge context (#358 U4)** —
  `Client.evaluate_categorical(..., per_session_context=...)` accepts exact
  `ResolvedTraceSelector` keys, plus legacy session-id keys only when the
  filtered population is unambiguous. A non-empty mapping resolves and
  deduplicates the U2 identity/scope population before any model call, bypasses
  AI.CLASSIFY with a recorded reason, and carries the same parameterized
  transcript/context binding through BigQuery AI.GENERATE, parse/NULL retry,
  and full Gemini API fallback. Unmapped traces still run without context;
  empty resolved work makes no model call. Context-aware logs redact model
  text/raw retry responses so a model echo cannot disclose trusted context.
- **Identity-safe categorical persistence and latest views (#358 U5)** —
  categorical result tables gain nullable identity and context-provenance
  columns through idempotent additive migrations; historical rows are not
  backfilled. Deploy and roll back in schema → writer → view order. Latest
  views preserve separate rows for identities that share a `session_id`; while
  data straddles the migration, a sole typed identity supersedes matching
  legacy metric/prompt rows, while zero or multiple identities retain the
  `legacy:<session_id>` lane. Trusted judge/golden-answer input and model
  echoes are never persisted — only SDK-owned provenance is. U5 closes the
  remaining #358 persistence/report gate and unlocks U6/#360.

### Changed

- **Migration guidance for session readers** — code that assumed
  `session_id` uniquely identified one trace must now catch
  `AmbiguousSessionError`, choose a candidate according to application policy,
  and pass the complete `candidate["selector"]` to `TraceSelector` and
  `get_trace_by_selector()`. Preserve explicit JSON `null` pins and
  `scope_signature`; dropping either can broaden a retry. Callers whose
  `session_id` resolves uniquely continue unchanged; callers that need every
  candidate can use `list_traces()` instead of a singular read. Legacy
  session-only report correlation remains supported only when exactly one
  candidate exists and otherwise fails closed.
- Rows with the same intrinsic identity and exact scope are indistinguishable
  to the selector contract and resolve as one candidate. Producers that need a
  finer boundary should record a distinct experiment/label scope or use their
  producer `trace_id`.
- Structured ambiguity payloads contain user/root-agent/experiment/label
  metadata and should be handled as sensitive data. They never include event
  content or judge context.
- This release aligns read, trajectory-evaluation, CLI/Remote Function,
  example, report, and categorical judge-context surfaces at one boundary.
  Context is trusted prompt material: it is a query parameter/model input,
  never SQL text, a job label, or persisted input. U5 now provides the
  identity-safe persistence/view-cardinality path for contextual results.

### Fixed

- **dashboard_v2: React Router upgraded past GHSA-qwww-vcr4-c8h2 (#394)**
  and postcss bumped (#393).

## [0.4.0] - 2026-06-18

### Release highlights

Richer analytics out of the box. A new `retail-returns` seed scenario gives
token-usage and latency demos real data to query the moment you seed a
dataset, the SDK's type surfaces now recognize the ADK 2.0 event vocabulary
end to end, and the quality report graduates from two pass/fail metrics to a
diagnostic view that tells you *why* a session failed and *what to fix*.

### Added

- **`retail-returns` seed-events scenario** — `bqaa seed-events --scenario
  retail-returns` generates a multi-agent refund/exchange trace (intake-triage,
  fraud-abuse, quality-defect) with `LLM_REQUEST`/`LLM_RESPONSE` token-usage
  and latency telemetry, so token/latency analytics and the `v_llm_response`
  view's `usage_*_tokens` / `total_ms` / `ttft_ms` columns are non-empty
  immediately. Emits one terminal `AGENT_COMPLETED` per session, deterministic
  outcome buckets (surfaced via `session_outcome_counts`), product-quality
  feedback text, and `legacy_crm_db` diagnostic errors for filterable demo
  queries. Output is deterministic for a fixed `(seed, now)`; existing
  `decision` / `decision-realistic` scenarios are unchanged and byte-identical.
- **ADK 2.0 event types across the SDK type surfaces** — the four
  #293-shipped event types are registered with full typed views and the two
  workflow-boundary types as header-only, across every consumer type surface,
  and `TOOL_COMPLETED` is extended with the long-running pair keys.
- **`SystemEvaluator`** as the preferred name for deterministic/code-defined
  metrics. `CodeEvaluator` is kept as a backward-compatible alias; calling
  `CodeEvaluator()` now emits `evaluator_name="system_evaluator"`.
- **Expanded quality report** — adds quality dimensions, correction analysis,
  execution traces, golden-Q&A grounding, and version filtering, so a failing
  session shows why it failed, whether the answer is correct, and what to fix
  (beyond the original `response_usefulness` / `task_grounding` pass/fail
  metrics).

## [0.3.4] - 2026-06-10

### Release highlights

Consume the graph you already deployed. `bqaa context-graph --graph <name>`
reads your property graph's definition back from BigQuery's
`INFORMATION_SCHEMA.PROPERTY_GRAPHS` and derives the ontology + binding from
it plus the live table schemas — no SQL file is passed to (or staged for) the
materializer. You deploy the graph with standard `bq` DDL once; from then on
the deployed graph is the single source of truth, so what you query with GQL
and what gets materialized can never drift apart. The docs (codelab, blog,
scheduled-deploy runbook, guides) now teach this flow exclusively.

### Added

- **Deployed-graph (`--graph`) materialization mode** — point the
  materializer at a property graph that already exists in BigQuery instead of
  a local DDL file. Available on every surface: `bqaa context-graph --graph`
  (CLI; accepts a bare name resolved in `--dataset-id`, or qualified
  `dataset.graph` / `project.dataset.graph`),
  `run_materialize_window(graph=...)` (Python API), `BQAA_GRAPH` (scheduled
  `run_job.py`), `deploy_cloud_run_job.sh --graph`, and the Terraform
  module's `graph` variable. The SDK fetches the normalized `CREATE PROPERTY
  GRAPH` statement from the dataset-qualified
  `INFORMATION_SCHEMA.PROPERTY_GRAPHS` view and feeds the existing
  schema-derive pipeline; a missing graph fails with an error that lists the
  graphs the dataset does contain. In deployed-graph deploys nothing is
  staged into the image and the entity-table bootstrap is skipped (the
  graph's existence proves its node/edge tables exist). Mutually exclusive
  with `--property-graph` and `--ontology`/`--binding`; incompatible with
  `--extraction-mode=compiled-only` (no reference extractors are staged in
  derived mode).

### Changed

- **Docs teach only the deployed-graph flow.** The codelab (+ regenerated
  Colab notebook), blog post, scheduled Context Graph deploy runbook, the
  Conversational Analytics-first guide, and the example READMEs now apply the
  table DDL + `CREATE PROPERTY GRAPH` to BigQuery as the one-time deploy step
  and materialize with `--graph` / `BQAA_GRAPH` / `graph =`. The file-based
  `--property-graph` mode from 0.3.3 keeps working for existing scripts and
  images but is no longer documented; prefer `--graph`.

## [0.3.3] - 2026-06-08

### Release highlights

Schema-derived Context Graph materialization, end to end. `bqaa context-graph
--property-graph property_graph.sql` now derives the ontology + binding from the
property graph plus live table schemas, so rename-free graphs need no
hand-written `ontology.yaml` / `binding.yaml` — and the same one-artifact flow
reaches the scheduled production path (Cloud Run deploy script, image builder,
`run_job.py`, and the Terraform module), with a split read-only-events /
writable-graph dataset contract. Explicit `--ontology` / `--binding` is retained
as the advanced override for descriptions, inheritance, derived properties,
renames, and the migration-v5 compiled-extractor path.

### Added

- **Schema-derived (`--property-graph`) materialization, local → production**
  (local: [#277](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/277)
  via [#278](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/278)–[#281](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/281),
  [#285](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/285),
  [#287](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/287);
  deploy: [#286](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/286)
  via [#288](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/288)–[#292](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/292))
  — `bqaa context-graph --property-graph property_graph.sql` derives the ontology
  + binding from the property graph + live table schemas, so no hand-written
  `ontology.yaml` / `binding.yaml` is needed for rename-free graphs. Scheduled
  production reaches parity: the Cloud Run deploy script, image builder,
  `run_job.py` (`BQAA_PROPERTY_GRAPH`), and the Terraform module all accept the
  one-artifact flow (placeholdered `property_graph.sql` + sibling
  `table_ddl.sql`), with a split read-only-events / writable-graph contract
  (events read-only; graph tables + `_bqaa_materialization_state` land in the
  graph dataset). Explicit `--ontology`/`--binding` is preserved as the advanced
  override (descriptions, inheritance, derived properties, renames, the
  migration-v5 compiled extractor).
- **Selectable `AI.GENERATE` extraction model**
  ([#298](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/298))
  — choose the model for the `ai-fallback` extraction across every surface:
  `run_materialize_window(endpoint=...)` (Python API), `bqaa context-graph
  --endpoint` (CLI), and `BQAA_ENDPOINT` for the scheduled `run_job.py` deploy.
  Short names resolve to the Vertex `locations/global` publisher URL, so Gemini
  3.x models such as `gemini-3.5-flash` work. Defaults to `gemini-2.5-flash`
  everywhere, so existing callers are unaffected; ignored under
  `--extraction-mode=compiled-only` (no AI call is made).

### Fixed

- **`run_job.py` table-DDL bootstrap mis-split on statement boundaries**
  ([#286](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/286))
  — `_bootstrap_entity_tables` split the DDL on `;` without accounting for
  comments or quoting, so a `;` inside a `--` comment (e.g. the codelab
  `table_ddl.sql`'s "materializer fills automatically; they are required")
  produced a comment-only fragment BigQuery rejected with "Unexpected end of
  statement" — and a `;` or `--` inside a string literal
  (`OPTIONS(description="has; semicolon")`, `DEFAULT 'a;b'`) or a backtick
  identifier could corrupt a customer's DDL. Replaced with a quote- and
  comment-aware splitter: it strips `--` line comments and `/* */` block
  comments and splits on `;` only at the top level (never inside `'`, `"`, or
  `` ` `` quoting). Found by a live `--property-graph` deploy smoke.

### Changed

- **Renamed the context-graph example for product-facing clarity**
  ([#282](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/282))
  — `examples/migration_v5/` → `examples/context_graph/` (the `migration_v5`
  label was internal milestone bookkeeping). The scheduled-deploy entrypoints
  move with it (`examples/context_graph/periodic_materialization/...`). The
  demo's default BigQuery dataset is now `context_graph` (was `migration_v5_demo`)
  and the Terraform example's graph dataset is `context_graph` (was
  `migration_v5_graph`). The user-facing docs (blog, codelab, runbook, deploy +
  Terraform READMEs) now lead with the one-artifact `property_graph.sql` path as
  primary and frame explicit `ontology.yaml` / `binding.yaml` as the advanced
  override. The previously executed demo notebook is archived as
  `examples/_archive/context_graph_historical_notebook.ipynb`. **Action for
  users:** update any deep links to `examples/migration_v5/...` and any reference
  to the `migration_v5_demo` dataset.

## [0.3.2] - 2026-05-22

### Release highlights

The migration-v5 production track lands the design-partner asks from
[#187](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/187)
end-to-end: backfill mode, compiled-only extraction (with zero-LLM
guarantee), explicit FK→PK mapping that re-enables MAKO self-edges,
an opt-in orphan-session watchdog, the Beat 5 feedback / reward
loop in both the demo and the live notebook, hardened deploy
defaults (split SAs + tunable retries), and a Terraform module
mirroring the bash deploy. The migration-v5 cron path is now
complete for audit-critical production deployments.

### Added

- **Backfill mode for `materialize_window`** ([#188](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/188),
  closes [#177](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/177))
  — `bqaa-materialize-window --backfill --from / --to --state-key-suffix`
  runs a one-shot historical window with isolated state-table
  rows (the suffix folds into the `state_key` hash, so backfill
  rows can't advance the steady-state cron checkpoint).
- **Compiled-only extraction mode + deploy path** ([#192](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/192),
  [#193](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/193),
  closes [#178](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/178))
  — `--extraction-mode=compiled-only` routes the orchestrator
  through structured extractors only, never calls `AI.GENERATE`,
  surfaces uncovered spans as typed `empty_extraction` failures
  with sample diagnostics. The deploy script (`#193`) stages
  `reference_extractor.py` into the container, wires
  `BQAA_REFERENCE_EXTRACTORS_MODULE`, and makes
  `roles/aiplatform.user` conditional (idempotently removes the
  grant when transitioning an existing ai-fallback deploy to
  compiled-only). `TestCompiledOnlyMakesZeroLLMCalls` proves the
  zero-LLM contract.
- **Explicit FK→PK mapping for binding columns** ([#191](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/191),
  [#222](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/222),
  closes [#179](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/179))
  — `from_columns` / `to_columns` accept `list[dict[str, str]]`
  shape (`[{src_decision_execution_id: id}]`) in addition to the
  legacy `list[str]`. Materializer, validators, and the PG DDL
  compiler consume the canonical
  `ResolvedRelationship.from_column_mapping`. MAKO's
  `evolvedFrom` / `supersededBy` self-edges are re-added to the
  migration v5 binding.
- **Orphan-session watchdog** ([#224](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/224),
  closes [#180](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/180))
  — opt-in via `--max-session-age-hours N`. Each cron pass scans
  for sessions whose first event is older than the cutoff but
  which never emitted `AGENT_COMPLETED`; flags them as
  `session_orphaned` failures and records the running set in the
  state table (`mode='orphan_scan'` + `mode='orphan_ledger'`
  rows). Strict `>` watermark, explicit timestamp-bound partition
  pruning on the resolved-orphan probe.
- **Migration v5 Beat 5 — feedback / reward loop** ([#227](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/227),
  [#228](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/228),
  closes [#181](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/181),
  [#184](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/184),
  [#185](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/185))
  — demo scope grows from 6 → 11 entities and 9 → 14
  relationships. Adds `BusinessConstraint`,
  `ConstraintApplication`, `RejectionReason`, `OutcomeSignal`,
  `RewardComputation` + their edges. The demo agent emits four
  new tools (`apply_constraint`, `record_rejection`,
  `record_outcome_signal`, `compute_reward`); the reference
  extractor covers all four; the notebook's new Beat 5 cells run
  the two payoff GQL traversals end-to-end against a live
  BigQuery scratch dataset (29 / 29 cells executed, counts 1–29,
  6 unique reward rows + 8 unique rejection rows verified live).
- **Split runtime + scheduler-caller SAs by default** ([#230](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/230),
  closes [#182](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/182))
  — `deploy_cloud_run_job.sh` creates two SAs by default:
  `bqaa-periodic-runtime-sa` (BigQuery + Vertex AI roles) and
  `bqaa-periodic-scheduler-sa` (only `roles/run.invoker` on the
  job). `--single-sa` is the escape hatch for the pre-#182
  combined identity. Least-privilege: scheduler-caller never
  needs BigQuery permissions.
- **Tunable `--max-retries` on Cloud Run Job** ([#230](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/230),
  closes [#183](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/183))
  — default 2 (was hard-coded 1). The orchestrator's session-
  level idempotency + append-only state table make additional
  retries safe. The retry count flows into `BQAA_MAX_RETRIES` on
  the job's env so the runtime's startup log surfaces it in
  `jsonPayload.max_retries` — operators correlating Cloud
  Monitoring alert noise with retry behaviour see the policy
  without `gcloud run jobs describe`.
- **Terraform module for periodic materialization** ([#231](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/231),
  closes [#186](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/186))
  — `examples/migration_v5/periodic_materialization/terraform/`
  mirrors the bash deploy's resources (graph dataset, both SAs,
  IAM bindings, Cloud Run v2 Job, Scheduler trigger) with
  defaults matching `deploy_cloud_run_job.sh`'s post-#230
  surface. New `build_image.sh` helper produces the staging
  layout the runtime needs. Image build/publish are intentionally
  outside the module — `var.image_uri` takes the published
  container image. `var.manage_apis` enables the required APIs
  on a clean project; `var.deletion_protection` matches the bash
  deploy's lifecycle. Live-verified end-to-end against
  `test-project-0728-467323`.

### Fixed

- **Orphan-watchdog empty-array streaming-insert crash hotfix** ([#225](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/225))
  — BigQuery's streaming-insert API rejects empty
  `ARRAY<STRING>` values with `Field value of
  flagged_session_ids cannot be empty.`. Pre-fix, every cron
  pass after [#224](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/224)
  crashed at insert time. Fix: omit nullable columns from the
  `insert_rows_json` payload when their value is `None` or
  empty.

## [0.3.1] - 2026-05-18

### Release highlights

Focused follow-up to 0.3.0 that publishes the periodic-materialization
production path. The `bqaa-materialize-window` CLI merged after the
0.3.0 cut, so customers `pip install`-ing the SDK couldn't run the
cron path the migration v5 playbook documents. 0.3.1 closes that gap
and ships the surrounding deployment artifacts and a behavior fix:

- **`bqaa-materialize-window` CLI on PyPI** ([#162](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/162))
  — cron-friendly scheduled-graph-refresh command, available as a
  standalone console script and as a `bq-agent-sdk materialize-window`
  subcommand.
- **Empty-extraction silent-failure mode closed** ([#167](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/167))
  — `ok=true` is now an honest signal; per-session extraction
  failures classify as `empty_extraction` vs `materialization_failed`
  and flip `ok=false`. **Operator-visible behavior change** (see
  Fixed).
- **Cloud Run Job + Cloud Scheduler example** ([#165](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/165),
  [#166](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/166))
  — packaged deployment template under
  `examples/migration_v5/periodic_materialization/` with
  one-command deploy + `--smoke` end-to-end verification.
- **Customer playbook** ([#168](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/168))
  — the production cron path documented end-to-end: required
  APIs/IAM, recommended schedules, JSON log shape, Cloud Monitoring
  alerts, state-table inspection, teardown, troubleshooting.

### Added

- **`bqaa-materialize-window` console script** (PR
  [#162](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/162)).
  New cron-friendly entry point for keeping the materialized graph
  fresh on a schedule. Shipped as a standalone console script
  (`bqaa-materialize-window`) and as a `bq-agent-sdk
  materialize-window` subcommand; both call paths share
  `src/bigquery_agent_analytics/materialize_window.py`. Terminal-
  event-driven discovery (`event_type = @completion_event_type`,
  partition-pruned), pinned `run_started_at` snapshot, append-only
  state table keyed on a content-derived `state_key` (project +
  dataset + graph + events_table + ontology fingerprint + binding
  fingerprint + discovery mode), overlap-windowed re-scan for
  late-arriving events, per-session loop with idempotent retries
  and checkpoint advance only on success, worst-status-wins
  per-table aggregation, structured JSON report with C2 compiled-
  extractor outcome counters (`compiled_unchanged` /
  `compiled_filtered` / `fallback_for_event`), binding-validate
  pre-flight, checkpoint that never regresses across overlap
  re-scans, numeric/identifier guardrails at the boundary. Exit
  codes: `0` clean, `1` expected failure (session error or
  binding drift), `2` unexpected internal error.

- **Migration v5 Cloud Run Job + Cloud Scheduler example** in
  [`examples/migration_v5/periodic_materialization/`](examples/migration_v5/periodic_materialization/)
  (PRs
  [#165](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/165),
  [#166](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/166)).
  Packaged Cloud Run Job + Cloud Scheduler deployment that wraps
  `bqaa-materialize-window` for the migration v5 binding. One-
  command `deploy_cloud_run_job.sh` creates a runtime service
  account with narrow IAM (`dataViewer` on the events dataset,
  `dataEditor` on the graph dataset, `bigquery.jobUser` +
  `aiplatform.user` at the project, `run.invoker` on the job for
  the scheduler SA), deploys the job, wires the Cloud Scheduler
  trigger, and optionally runs `--smoke` to verify end-to-end in
  one shot. IAM matrix, dataset-role contract (events read-only,
  graph read/write), and live-deploy evidence captured against the
  canonical test project.

- **Migration v5 periodic materialization playbook** in
  [`examples/migration_v5/periodic_materialization/README.md`](examples/migration_v5/periodic_materialization/README.md)
  (PR [#168](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/168)).
  Documents the customer path for keeping the MAKO graph fresh on
  a schedule: local dry-run via `run_job.py`, Cloud Run Job +
  Cloud Scheduler deployment with `--smoke`, required APIs and
  IAM, recommended schedules, Cloud Logging JSON report shape,
  Cloud Monitoring alerts, state-table inspection, teardown, and
  troubleshooting. Complements the migration v5 four-guarantee
  notebook by covering the production cron path.

### Fixed

- **`materialize-window` no longer reports `ok=true` on silent
  extraction failures** (PR
  [#167](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/167)).
  Previously, when per-event extraction returned an empty graph
  (e.g., runtime SA missing `roles/aiplatform.user` so every
  `AI.GENERATE` call failed and was swallowed), the orchestrator
  reported `sessions_materialized == sessions_discovered`,
  `ok=true`, and an empty `rows_materialized` dict. Operators
  alerting on `jsonPayload.ok` saw "all good" while the entity
  tables stayed empty. Now, after `materialize_with_status`
  succeeds, the orchestrator inspects the materialized rows and
  per-table statuses; sessions producing zero materialized rows
  break the loop and classify the failure as
  `empty_extraction` (extraction returned empty — check AI/IAM)
  or `materialization_failed` (extraction produced rows but every
  insert failed — check write perms / schema). `ok=false` is the
  unmistakable red signal, and `failures[].error_code`
  distinguishes the failure mode without log digging. Per-table
  statuses now also surface in `result.table_statuses` for
  failed sessions (previously only `ok` sessions contributed).
  **Operator-visible behavior change**: alerts on
  `jsonPayload.ok=false` are sufficient; no second-line
  `rows_materialized == {}` check needed. The empty-window
  heartbeat path (`sessions_discovered == 0`) is unchanged — an
  idle cron firing still reports `ok=true`.

## [0.3.0] - 2026-05-15

### Release highlights

Substantial feature release covering three major workstreams that landed
between 0.2.3 and 0.3.0:

- **Compiled structured extractors — full Phase C pipeline**
  ([#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75))
  — deterministic source generation, JSON-to-plan parsing, LLM-driven plan
  resolution, retry-on-gate-failure orchestration, runtime fallback wiring,
  runtime extractor-registry adapter, orchestrator call-site swap,
  compile-and-measure utility, revalidation harness, BigQuery-table bundle
  mirror, ``bqaa-revalidate-extractors`` CLI with ``--events-bq-query-file``,
  and an operational rollout guide. Replaces per-event LLM extraction with
  deterministic code on the hot path while preserving the LLM fallback for
  unrecognized event shapes.
- **Ontology runtime reader**
  ([#58](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/58)
  reader follow-on to PR #92's concept-index emission) —
  ``OntologyRuntime`` façade, ``EntityResolver`` Protocol with two reference
  implementations (``ExactEntityResolver``, ``LabelSynonymResolver``), and
  ``ConceptIndexLookup`` with fingerprint-strict verification across three
  trust points (eager ``verify()`` at construction, explicit re-checks,
  per-query ``WHERE compile_fingerprint`` defense in depth). Stable failure
  codes (``FingerprintMismatchError``, ``MetaTableMissingError``,
  ``MetaTableEmptyError``, ``MetaTableMultipleRowsError``).
- **Binding + extraction validation toolkit**
  ([#76](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/76),
  [#105](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/105))
  — ``validate_extracted_graph(...)``,
  ``validate_extracted_graph_from_ontology(...)``,
  ``validate_binding_against_bigquery(...)`` Python APIs;
  ``bq-agent-sdk binding-validate`` CLI for pre-flight validation;
  ``ontology-build --validate-binding`` and ``--location`` flags.

Examples shipped alongside the SDK release: the MAKO four-guarantee notebook
demonstrating the compiled-extractor pipeline end-to-end
([#107](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/107)),
and the A2A joint-lineage demo with auditor projections, the receiver
``A2A_INTERACTION`` typed view, and an audit-analyst agent that closes the
BQAA loop
([#129](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/129)).

### Added

- **``A2A_INTERACTION`` typed view (``adk_a2a_interactions``)** in
  ``src/bigquery_agent_analytics/views.py`` (PR
  [#136](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/136)).
  Surfaces the BQ AA Plugin's caller-side A2A delegation rows
  with JSON-extracted lineage columns —
  ``a2a_task_id``, ``a2a_context_id``, ``a2a_request``,
  ``a2a_response``, plus a ``receiver_session_id_from_response``
  COALESCE — so downstream consumers can join caller and receiver
  traces without writing the JSON-extraction SQL by hand. Used by
  the A2A joint-lineage demo's auditor projection.
- **``CodeEvaluator.context_cache_hit_rate(...)`` + CLI support**
  (PR [#114](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/114)).
  New pre-built evaluator in
  ``src/bigquery_agent_analytics/evaluators.py`` that measures
  Gemini context-cache prefix-hit rate
  (``cached_tokens / input_tokens``) per session, with
  cold-start / warm rate thresholds and an explicit
  ``fail_on_missing_telemetry`` switch. Wired through the
  ``bqaa evaluate --evaluator context_cache_hit_rate`` CLI path
  (``src/bigquery_agent_analytics/cli.py``).
- **``gm compile --emit-concept-index`` / ``--concept-index-table``**
  CLI flags in ``src/bigquery_ontology/cli.py`` (PR
  [#92](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/92),
  issue
  [#58](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/58)
  Phase 1). Emits a fingerprint-stamped concept-index table
  (``label`` / ``synonym`` / ``notation`` rows + ``__meta``)
  that the ontology runtime reader (above) verifies against.
  ``--concept-index-table`` is required when ``--emit-concept-index``
  is set — no silent global default.
- **``ontology-build --skip-property-graph``** flag in
  ``src/bigquery_agent_analytics/cli.py`` (PR
  [#108](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/pull/108),
  issue
  [#104](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/104)).
  Materializes node and edge tables without issuing the
  ``CREATE OR REPLACE PROPERTY GRAPH`` statement, letting users
  own their property-graph DDL while still letting the SDK
  populate the backing tables.
- **Ontology runtime reader** in
  ``bigquery_agent_analytics.ontology_runtime`` and
  [`docs/ontology_runtime_reader.md`](docs/ontology_runtime_reader.md).
  Issue [#58](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/58)
  reader follow-on to PR #92's concept-index emission.
  Public surface:
  * ``OntologyRuntime`` — façade that loads
    ``Ontology + Binding`` (from YAML files or in-memory
    models) plus an optional :class:`ConceptIndexLookup`
    wired to the emitted BigQuery table. Read-only
    accessors over entities / relationships / synonyms /
    annotations / SKOS schemes / notations / labels;
    provenance properties (``compile_fingerprint`` /
    ``compile_id``) computed locally.
  * ``EntityResolver`` Protocol + two reference
    implementations: ``ExactEntityResolver`` (in-memory
    match on ``entity_name``, no BQ roundtrip) and
    ``LabelSynonymResolver`` (BQ-backed match against the
    concept-index ``label`` / ``synonym`` / ``notation``
    rows, re-ranked by label-kind priority
    ``name > pref > alt > hidden > synonym > notation``).
    **No embedding / LLM / fuzzy in this slice** — explicit
    non-goals; future PRs can implement the Protocol
    without touching the runtime surface.
  * ``ConceptIndexLookup`` — BigQuery-backed accessor that
    is **fingerprint-strict**. Three trust points: eager
    ``verify()`` at construction (compares the table's
    ``__meta`` row against the locally-computed
    ``compile_fingerprint(ontology_fp, binding_fp,
    compiler_version)``); explicit ``verify()`` method for
    re-checks before long batches; per-query
    ``WHERE compile_fingerprint = @expected_fp`` as defense
    in depth so stale rows can't surface even mid-flight.
    Three lookup methods: ``lookup_by_label`` (with
    label-kind / language / case-insensitive filters),
    ``lookup_by_entity_name``, ``lookup_by_notation``.
    Stable failure codes: ``FingerprintMismatchError``,
    ``MetaTableMissingError``, ``MetaTableEmptyError``,
    ``MetaTableMultipleRowsError`` — all subclass
    ``ConceptIndexError``.
  CI suite (55 cases) uses in-memory fake BQ clients;
  live test (gated behind ``BQAA_RUN_LIVE_ONTOLOGY_RUNTIME_TESTS=1``)
  emits a real concept-index via PR #92's path, attaches
  the runtime, runs resolver queries against the live
  table, asserts provenance, drops the tables on the way
  out. Closes the last feature dependency for #107's
  four-guarantee notebook (the resolve beat).
- **Compiled-extractor rollout guide** at
  [`docs/extractor_compilation_rollout_guide.md`](docs/extractor_compilation_rollout_guide.md).
  Operational playbook for the Phase C pipeline (issue
  [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75))
  stitching the five stages — Compile, Publish, Sync, Wire,
  Revalidate — into one flow. Treats Publish/Sync as the
  remote-runtime path; local / co-located deployments can
  shortcut to Compile → Wire → Revalidate. Worked BKA
  example uses Python snippets for the non-CLI stages
  (``measure_compile``, ``publish_bundles_to_bq``,
  ``sync_bundles_from_bq``,
  ``OntologyGraphManager.from_bundles_root``) and the real
  ``bqaa-revalidate-extractors`` shell invocation only
  where a CLI actually exists. Documents the **four trust
  gates** across the pipeline — the compile-time smoke gate
  inside ``compile_extractor`` (``load_callable_from_source``
  + ``run_smoke_test``, not ``load_bundle`` itself: there's
  no manifest at compile time) plus three real
  ``load_bundle`` runs at pre-publish, post-sync, and
  runtime-startup discovery — so the trust model is one
  mental model across the pipeline.
  Includes a failure-recovery playbook keyed on the stable
  failure codes each stage emits.
- **``--events-bq-query-file`` for ``bqaa-revalidate-extractors``**
  (issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  CLI follow-up). The CLI now accepts a BigQuery event
  source in addition to ``--events-jsonl``; the two are
  mutually exclusive and exactly one must be supplied.
  Contract: the SQL must produce exactly one column named
  ``event_json`` (STRING) per row, containing a JSON-encoded
  event dict — same shape ``--events-jsonl`` consumes
  line-by-line. The CLI does NOT auto-shape
  ``bigquery.Row`` objects; the query writer controls
  projection via ``TO_JSON_STRING(STRUCT(...))``. Row-level
  errors (missing column, non-string value, malformed JSON,
  non-dict decode) surface as exit 2 with the 0-based row
  index named so an operator can find the offender with
  ``LIMIT N OFFSET row_index``. BigQuery-side exceptions
  (auth, syntax, table-not-found, permission) are caught and
  surfaced with type + message — no traceback escapes.
  ``--bq-project`` is optional: the BigQuery client falls
  back to Application Default Credentials / environment for
  project inference; if both are absent the CLI exits 2 with
  ``Set --bq-project explicitly`` rather than confusing the
  operator with a downstream API error. ``--bq-location``
  defaults to ``US``. Client construction is centralized
  behind ``_make_bq_client(project, location)`` so unit
  tests inject in-memory fakes via ``monkeypatch.setattr``
  rather than wiring through every call site. CI tests
  (11 new cases) cover the happy path, ADC inference,
  no-project-anywhere, query exceptions, every row-shape
  failure mode, the mutex on event sources (both / neither),
  and the empty-SQL-file edge. Live BQ test
  (``tests/test_extractor_compilation_cli_revalidate_bq_live.py``)
  is gated behind ``BQAA_RUN_LIVE_BQ_REVALIDATE_TESTS=1``;
  it creates a temp table, inserts two ``event_json`` rows,
  runs the CLI, asserts the report is written with both
  events as compiled_unchanged + parity_matches, deletes
  the table on the way out.
- **``bqaa-revalidate-extractors`` CLI** in
  `bigquery_agent_analytics.extractor_compilation.cli_revalidate`
  and
  [`docs/extractor_compilation_revalidate_cli.md`](docs/extractor_compilation_revalidate_cli.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  follow-up to Milestone C2.d — operationalizes
  ``revalidate_compiled_extractors`` so ops can run periodic
  revalidation without writing Python. **Local inputs
  only** this round; ``--events-bq-query`` lands in a
  follow-up so the auth/location/pagination surface gets
  isolated from the operational-loop contract.
  Flags: ``--bundles-root`` (auto-detects the fingerprint
  from the first bundle's manifest; mixed fingerprints
  fail-closed), ``--events-jsonl`` (one event per line,
  malformed lines abort with line number), ``--reference-
  extractors-module`` (dotted path; module exposes
  ``EXTRACTORS: dict[str, callable]``, ``RESOLVED_GRAPH``
  from ``resolve(ontology, binding)``, and optionally
  ``SPEC`` — the CLI carries no ontology/binding flags
  because the reference module owns the validator-input
  contract), ``--thresholds-json`` (optional; JSON object
  with any subset of ``RevalidationThresholds`` fields,
  bounds-checked via the existing ``__post_init__``),
  ``--report-out`` (combined JSON of the raw
  ``RevalidationReport`` plus the ``ThresholdCheckResult``).
  Exit codes are deliberately narrow: ``0`` pass / ``1``
  threshold violation (report still written) / ``2``
  usage-or-input error (report not written). Wired through
  ``pyproject.toml [project.scripts]`` so
  ``pip install`` exposes the binary.
- **BigQuery-table bundle mirror** in
  `bigquery_agent_analytics.extractor_compilation.bq_bundle_mirror`
  and
  [`docs/extractor_compilation_bq_bundle_mirror.md`](docs/extractor_compilation_bq_bundle_mirror.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.c.3 — publishes compiled bundles to a BigQuery
  table and syncs them back into a local directory for
  C2.a's existing loader. Runtime path stays
  ``sync_bundles_from_bq → discover_bundles →
  from_bundles_root``; the mirror is a utility, not a
  runtime loader. Public surface:
  ``publish_bundles_to_bq(bundle_root, store,
  bundle_fingerprint_allowlist=None)`` and
  ``sync_bundles_from_bq(store, dest_dir,
  bundle_fingerprint_allowlist=None)``. Both call
  :func:`load_bundle` as a gate — publish refuses bundles
  that wouldn't load at the runtime; sync refuses bundles
  whose reconstruction the loader rejects, scrubbing any
  partial directory it wrote. Sync writes each
  fingerprint to a side-by-side **staging directory** and
  runs ``load_bundle`` on the staged copy before performing
  a **staged replace** of the target (the rmtree+move pair
  is not strictly atomic — a crash between the two leaves
  the bundle absent on disk, recoverable by re-sync — but
  the load-bundle-failure direction *is* atomic, so a bad
  mirror row never destroys a previously-good local
  bundle).
  Strict bundle-shape check: the table stores exactly two
  rows per fingerprint (``manifest.json`` + the manifest's
  ``module_filename``); ``unexpected_file`` codes reject
  anything else. The manifest's own ``module_filename`` is
  shape-checked at sync (bare filename — no separators, no
  ``..``, no NUL); a path-separator value surfaces as
  ``manifest_row_unreadable`` instead of raising
  ``FileNotFoundError`` at the write step.
  ``invalid_bundle_path`` rejects traversal / absolute /
  backslash / NUL paths before writing to disk.
  ``duplicate_row`` rejects two rows sharing the same
  ``(fingerprint, bundle_path)`` (BigQuery has no unique
  constraint; the mirror enforces uniqueness at sync).
  ``duplicate_fingerprint`` rejects publish-side cases
  where two subdirs of ``bundle_root`` claim the same
  manifest fingerprint — neither is published, so the
  table can't end up with logical duplicates.
  ``malformed_row`` rejects rows with wrong field types.
  Idempotent republish via DELETE+INSERT in
  ``BigQueryBundleStore.publish_rows`` —
  re-publishing the same fingerprint replaces the prior
  rows rather than accumulating duplicates. The DELETE +
  ``insert_rows_json`` are NOT a single atomic
  transaction; a transient INSERT failure leaves rows
  missing until the caller re-runs publish (recoverable;
  documented in the class docstring).
  ``publish_rows`` also raises ``ValueError`` on duplicate
  ``(fingerprint, bundle_path)`` input pairs as defense in
  depth.
  ``BundleStore`` is a Protocol so tests can pass in-memory
  fakes; ``BigQueryBundleStore`` is the concrete
  implementation wrapping ``google.cloud.bigquery``.
  ``BUNDLE_MIRROR_TABLE_SCHEMA`` is exported for callers
  who need to create the table themselves (or
  ``BigQueryBundleStore.ensure_table()`` does it
  idempotently). Failure codes are stable strings;
  per-bundle problems land in ``failures`` instead of
  raising. Store exceptions (BQ-side: network, auth, table
  missing) propagate. Out of scope: GCS-backed signed-URL
  fetch, caching / TTL, garbage collection, multi-region
  replication.
- **Revalidation harness for compiled structured extractors**
  in
  `bigquery_agent_analytics.extractor_compilation.revalidation`
  and
  [`docs/extractor_compilation_revalidation.md`](docs/extractor_compilation_revalidation.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.d — turns the compiled path from "works in tests" into
  "keeps proving itself after rollout." Public surface:
  ``revalidate_compiled_extractors(events,
  compiled_extractors, reference_extractors, resolved_graph,
  ...)`` drives ``run_with_fallback`` (with a no-op fallback)
  over a batch of events AND calls the reference extractor
  directly, aggregating the per-event outcomes into a
  ``RevalidationReport`` with **two orthogonal dimensions**:
  (1) runtime decision — per-event-type ``EventTypeCounts``
  plus totals for ``compiled_unchanged`` /
  ``compiled_filtered`` / ``fallback_for_event``, with
  ``compiled_path_faults`` split out so bundle bugs (the
  wrapper's ``compiled_exception`` audit field covers
  exceptions, wrong return type, and malformed result
  internals) are distinguishable from ontology drift; (2)
  agreement against reference — ``parity_matches`` /
  ``parity_divergences`` / ``parity_not_checked`` using a
  three-comparator parity check: ``_compare_nodes`` and
  ``_compare_span_handling`` from ``measurement.py`` plus
  ``_compare_edges`` in ``revalidation.py`` (same edge_id
  set with matching relationship_name / endpoints / property-
  set per shared edge; duplicate edge_ids on either side
  reported as a divergence rather than silently collapsed by
  dict keying, since #76 doesn't enforce edge-id
  uniqueness). The parity dimension catches **schema-valid
  but semantically wrong** outputs the validator would
  silently accept. **Every failure mode on the reference
  side becomes a parity divergence, never a batch abort**:
  exceptions, non-``StructuredExtractionResult`` returns
  (including ``None``), and comparator crashes all funnel
  into the divergence channel with a descriptive string. Headline KPIs:
  ``compiled_unchanged_rate`` (schema safety) and
  ``parity_match_rate`` (semantic agreement; denominator
  excludes ``parity_not_checked`` so wrapper-filtered events
  don't conflate with wrong-output events). Sample
  divergences are capped (per-dimension, independently) at 10
  by default. Skipped events (event_types without a compiled
  or reference extractor, malformed events) are counted
  separately from the rate denominators.
  ``check_thresholds(report, RevalidationThresholds(...))``
  evaluates the same report against policy gates;
  ``RevalidationThresholds`` validates rates are in
  ``[0, 1]`` (and rejects NaN / bool) at construction so a
  typo like ``max_fallback_for_event_rate=5`` fails loud
  instead of silently disabling the gate. Multiple
  thresholds all evaluated (no short-circuit), violations as
  human-readable strings naming the failed rate and bound.
  ``RevalidationReport.to_json()`` is deterministic for
  persistence + cross-run diffing. Out of scope (deferred):
  scheduled / cron orchestration, BigQuery / disk
  persistence, CLI binary, sampling strategy, auto-fix
  workflows.
- **Orchestrator call-site swap for compiled structured
  extractors** in
  `bigquery_agent_analytics.ontology_graph.OntologyGraphManager`
  and
  [`docs/extractor_compilation_orchestrator_swap.md`](docs/extractor_compilation_orchestrator_swap.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.c.2 — the actual call-site swap that puts compiled
  extractors on the runtime path. New classmethod
  ``OntologyGraphManager.from_bundles_root(*, project_id,
  dataset_id, ontology, binding, bundles_root,
  expected_fingerprint, fallback_extractors, ...)`` builds the
  C2.c.1 registry adapter internally and constructs a manager
  whose ``extractors`` dict is the wrapped registry — so the
  existing ``run_structured_extractors`` call inside
  ``extract_graph`` picks up compiled-with-fallback behavior
  automatically. Manager exposes ``manager.runtime_registry:
  WrappedRegistry | None`` as the audit handle (non-``None``
  when bundle-wired; cross-reference
  ``runtime_registry.bundles_without_fallback`` /
  ``fallbacks_without_bundle`` /  ``discovery.failures`` for
  rollout-coverage telemetry). The existing ``__init__`` and
  ``from_ontology_binding`` paths are unchanged — direct-
  constructor callers leave ``runtime_registry = None`` and
  back-compat holds by construction. Compiled-only event_types
  without a matching fallback are NOT registered (fail-closed
  per C2.b's safety contract). Out of scope (deferred): BQ-
  table mirror (C2.c.3), revalidation harness (C2.d),
  ``AI.GENERATE`` fallback adapter.
- **Runtime extractor-registry adapter for compiled structured
  extractors** in
  `bigquery_agent_analytics.extractor_compilation.runtime_registry`
  and
  [`docs/extractor_compilation_runtime_registry.md`](docs/extractor_compilation_runtime_registry.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.c.1 — the adapter that glues C2.a's
  ``discover_bundles`` and C2.b's ``run_with_fallback`` into one
  call. Public surface:
  ``build_runtime_extractor_registry(*, bundles_root,
  expected_fingerprint, fallback_extractors, resolved_graph,
  event_type_allowlist, on_outcome)`` returning
  ``WrappedRegistry(extractors, discovery,
  bundles_without_fallback, fallbacks_without_bundle)``. The
  ``extractors`` dict is ready to pass straight into the
  existing ``run_structured_extractors`` hook. Wiring matrix:
  compiled+fallback → wrapped closure that calls
  ``run_with_fallback``; fallback-only → original callable
  registered unchanged; **compiled-only → skipped and recorded
  in ``bundles_without_fallback``** (C2's safety contract
  requires a fallback; fail-closed default). The inverse
  ``fallbacks_without_bundle`` audit surface records every
  event_type whose fallback has *no usable compiled registry
  entry* — that includes "bundle never built" and "bundle
  exists but discovery rejected it" (fingerprint mismatch,
  collision, ``manifest_unreadable``); rollout telemetry that
  wants to distinguish those cases should cross-reference
  ``discovery.failures``. ``fallback_extractors`` values are
  validated to be callable at build time (rejects ``None`` /
  non-callable with a ``TypeError`` naming the offending
  event_type) so misconfiguration surfaces immediately rather
  than silently in ``run_structured_extractors``.
  ``event_type_allowlist`` filters both candidate pools. The
  ``on_outcome`` callback fires on every wrapped invocation
  including ``compiled_unchanged`` (denominator metric for
  compiled-vs-fallback rate analysis); callback exceptions
  propagate. **This PR ships the adapter, not the orchestrator
  call-site swap** — that's C2.c.2. Out of scope (deferred):
  BQ mirror (C2.c.3), revalidation harness (C2.d),
  ``AI.GENERATE`` fallback adapter.
- **Runtime fallback wiring for compiled structured extractors**
  in
  `bigquery_agent_analytics.extractor_compilation.runtime_fallback`
  and
  [`docs/extractor_compilation_runtime_fallback.md`](docs/extractor_compilation_runtime_fallback.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.b — the runtime safety net for compiled extractors.
  Public surface: ``run_with_fallback(*, event, spec,
  resolved_graph, compiled_extractor, fallback_extractor)``
  returning ``FallbackOutcome`` with ``decision`` ∈
  ``{\"compiled_unchanged\", \"compiled_filtered\",
  \"fallback_for_event\"}``. Validates the compiled extractor's
  output via #76's ``validate_extracted_graph`` and routes by
  failure scope: per-element failures (NODE / EDGE / FIELD with
  pinpointable ``node_id`` / ``edge_id``) drop the offending
  elements with orphan cleanup AND downgrade the event's
  ``span_id`` from ``fully_handled_span_ids`` to
  ``partially_handled_span_ids`` so the AI transcript still sees
  the source span and can recover the dropped facts. EVENT-
  scope failures, compiled-extractor exceptions, wrong return
  types, and unpinpointable failures all trigger
  ``fallback_for_event``. The wrapper does not validate the
  fallback output and does not catch fallback exceptions —
  fallback is the trusted runtime baseline (handwritten
  extractor or ``AI.GENERATE``). Out of scope (deferred to
  C2.c/d): orchestrator call-site swap, BQ-table mirror,
  revalidation harness.
- **Bundle loader + minimal runtime discovery for compiled
  structured extractors** in
  `bigquery_agent_analytics.extractor_compilation.bundle_loader`
  and
  [`docs/extractor_compilation_bundle_loader.md`](docs/extractor_compilation_bundle_loader.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR C2.a — the trust boundary between on-disk compiled bundles
  and the runtime that's about to import + execute them. Public
  surface: ``load_bundle(bundle_dir, *, expected_fingerprint,
  expected_event_types)`` and ``discover_bundles(parent_dir, *,
  expected_fingerprint, event_type_allowlist)`` returning
  ``LoadedBundle`` / ``LoadFailure`` / ``DiscoveryResult``.
  Stable ``LoadFailure`` codes — ``manifest_missing`` /
  ``manifest_unreadable`` / ``fingerprint_mismatch`` /
  ``event_types_mismatch`` / ``module_not_found`` /
  ``import_failed`` (catches both ``Exception`` and
  ``BaseException`` so a malicious or buggy bundle can't tear
  down the loading process) / ``function_not_found`` /
  ``function_signature_mismatch`` / ``event_type_collision``.
  The loader never raises; every failure surfaces as a
  structured record. The fingerprint check runs *before* module
  import, so a bundle with a wrong fingerprint can't side-effect
  via a broken module. Multi-event bundles register the same
  callable under each declared event_type. Discovery fails
  closed on event-type collisions: dropped from the registry,
  one ``LoadFailure`` per claimant, other event_types from the
  same bundles still register if unique. Out of scope (deferred
  to C2.b/c/d): per-field/node/edge fallback through #76's
  validator, BQ-table mirror, ontology-graph call-site swap,
  revalidation harness.
- **Compile-and-measure utility + BKA-decision end-to-end proof**
  in `bigquery_agent_analytics.extractor_compilation.measurement`
  and
  [`docs/extractor_compilation_bka_measurement.md`](docs/extractor_compilation_bka_measurement.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4c — wraps ``compile_with_llm`` with a parity check against
  a known-good *reference* extractor. Public surface:
  ``measure_compile(...)`` returning ``CompileMeasurement`` (a
  JSON-serializable record covering loop outcome, bundle
  fingerprint, per-attempt failure codes, per-axis parity counts,
  and audit fields like model_name / source / sample_session_ids
  / captured_at). Loop failure is captured in the record rather
  than raised — callers route on ``ok`` / ``parity_ok``. The
  first concrete consumer is ``extract_bka_decision_event``;
  ``measure_compile`` itself is generic so future extractor
  baselines can reuse the parity logic. CI path (deterministic
  fake LLM client) is merge-blocking and runs without an API key;
  gated live path
  (``BQAA_RUN_LIVE_TESTS=1`` + ``BQAA_RUN_LIVE_LLM_COMPILE_TESTS=1``)
  exercises the same pipeline against real ``agent_events`` rows
  and a real Gemini model, regenerating the checked-in
  measurement artifact at
  ``tests/fixtures_extractor_compilation/bka_decision_measurement_report.json``.
- **Retry-on-gate-failure orchestrator for compiled structured
  extractors** in
  `bigquery_agent_analytics.extractor_compilation.retry_loop` and
  [`docs/extractor_compilation_retry_loop.md`](docs/extractor_compilation_retry_loop.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.2.2.c.2 — wires the resolver prompt + parser + renderer
  + ``compile_extractor`` + diagnostic builders into a single
  loop that retries the LLM with structured feedback on every
  gate failure. Public surface:
  ``compile_with_llm(extraction_rule, event_schema, llm_client,
  compile_source, max_attempts)`` returning
  ``RetryCompileResult`` (``ok`` / ``manifest`` / ``bundle_dir``
  / ``attempts`` / ``reason``); ``AttemptRecord`` with one
  failure channel populated per failed iteration
  (``plan_parse_error`` / ``render_error`` / ``compile_result``)
  so telemetry can route on field name; ``build_retry_prompt(*,
  original_prompt, prior_response, diagnostic)`` as the pure
  prompt-stitching function. ``max_attempts=1`` runs once with
  no retry; values below 1 raise ``ValueError``. LLM-client
  exceptions (auth / quota / network) propagate unchanged so the
  loop never silently retries non-gate failures.
  ``compile_source`` is a caller-supplied closure
  ``(plan, source) -> CompileResult`` that wraps
  ``compile_extractor`` with the per-call inputs (sample events,
  spec, parent bundle dir, fingerprint inputs, etc.) — keeps the
  loop signature narrow and makes the loop trivially testable
  with stubs. End-to-end test in
  ``tests/test_extractor_compilation_retry_loop.py`` wires the
  real ``compile_extractor`` through the loop to prove the
  parser/renderer/compiler stack lines up.
- **Diagnostic builders for compiled-extractor retry feedback** in
  `bigquery_agent_analytics.extractor_compilation.diagnostics` and
  [`docs/extractor_compilation_diagnostics.md`](docs/extractor_compilation_diagnostics.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.2.2.c.1 — turns each compile-gate failure into a string
  the LLM can act on, ready for embedding in retry prompts.
  Public surface: ``build_plan_parse_diagnostic(error)`` /
  ``build_ast_diagnostic(report)`` / ``build_smoke_diagnostic(
  report)`` /
  ``build_compile_result_diagnostic(result)`` plus a
  ``build_gate_diagnostic(kind, payload)`` dispatcher
  (``kind ∈ {"parse", "ast", "smoke", "compile"}``).
  ``build_compile_result_diagnostic`` covers the top-level
  ``CompileResult`` envelope, including the
  ``invalid_identifier`` / ``invalid_event_types`` /
  ``load_error`` failure modes that don't surface through any
  single gate's report (e.g., the LLM emits a structurally-valid
  plan with the wrong ``event_type`` — parser and AST pass, but
  ``compile_extractor`` rejects it for missing sample coverage).
  Output is **actionable** (each per-failure entry carries the
  stable failure ``code`` plus a dotted ``path`` or source line
  so the LLM can grep its own response), **bounded** (each
  section capped at the first ten entries with a truncation
  summary; multi-line tracebacks reduced to their last
  informative line), and **deterministic** (same input report →
  byte-identical output). PR 4b.2.2.c.2 uses these to build
  retry prompts; this PR ships the diagnostic format on its own
  so the wording can be locked down before the retry loop
  depends on it.
- **LLM-driven plan resolver for compiled structured extractors**
  in
  `bigquery_agent_analytics.extractor_compilation.plan_resolver`
  and
  [`docs/extractor_compilation_plan_resolver.md`](docs/extractor_compilation_plan_resolver.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.2.2.b — wraps an injectable LLM client to map a raw
  ``(extraction_rule, event_schema)`` pair into a
  ``ResolvedExtractorPlan``. Public surface:
  ``LLMClient`` ``Protocol`` with one method
  (``generate_json(prompt, schema) -> dict``);
  ``build_resolution_prompt(rule, schema)`` producing the
  deterministic prompt (sort-keyed JSON throughout, embeds the
  exported JSON Schema, instructs the LLM to use only paths that
  exist in the schema, use Python-identifier-shaped names, omit
  uncertain optional fields rather than invent them);
  ``PlanResolver(llm_client).resolve(rule, schema)`` doing
  prompt → LLM call → ``parse_resolved_extractor_plan_json``.
  ``PlanParseError`` and any exception the LLM client raises
  propagate unchanged so PR 4b.2.2.c can layer typed retry on
  top. **Adapter-free** — no ``google-genai`` import; concrete
  provider adapters and retry orchestration land in PR 4b.2.2.c
  / PR 4c. Tests use fake ``LLMClient`` implementations with
  pre-canned responses; no real LLM calls.
- **JSON-to-plan parser for compiled structured extractors** in
  `bigquery_agent_analytics.extractor_compilation.plan_parser` and
  [`docs/extractor_compilation_plan_parser.md`](docs/extractor_compilation_plan_parser.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.2.2.a — turns a JSON payload (string or already-parsed
  dict) into a ``ResolvedExtractorPlan`` ready for 4b.2.1's
  ``render_extractor_source``. Public surface:
  ``parse_resolved_extractor_plan_json(payload)`` returning a
  validated plan, plus ``PlanParseError`` carrying a stable
  ``code``, dotted ``path``, and human-readable ``message``.
  Stable failure codes: ``invalid_json``, ``wrong_root_type``,
  ``missing_required_field``, ``unknown_field``, ``wrong_type``,
  ``empty_string``, ``empty_path``, ``invalid_identifier``,
  ``duplicate_property_name``, ``invalid_plan``. Also exports
  ``RESOLVED_EXTRACTOR_PLAN_JSON_SCHEMA`` — a Draft-2020-12 JSON
  Schema dict with ``additionalProperties: false`` that PR
  4b.2.2.b will hand directly to the LLM client's structured-
  output mode (Gemini's ``response_schema``, etc.) so the LLM is
  constrained to emit *structurally valid* JSON. (Schema-passing
  payloads can still fail parser semantic checks — Python-
  identifier shape, function-name keyword exclusion, duplicate
  property names — which aren't expressible in plain JSON Schema
  and stay parser-only.)
  **No LLM call lives here** — the parser is the deterministic
  boundary every LLM-emitted plan must cross. PR 4b.2.2.b owns
  the prompt and the LLM step that produces this JSON. Locked
  down by a golden BKA fixture
  (``tests/fixtures_extractor_compilation/plan_bka_decision.json``)
  whose parsed plan renders + compiles end-to-end through 4b.2.1
  + 4b.1, plus 38 schema and semantic rejection cases and 8
  schema-conformance cases (55 total).
- **Deterministic source generator for compiled structured
  extractors** in
  `bigquery_agent_analytics.extractor_compilation.template_renderer`
  and
  [`docs/extractor_compilation_template_renderer.md`](docs/extractor_compilation_template_renderer.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.2.1 — turns a pre-resolved
  ``ResolvedExtractorPlan`` into a Python source string that 4b.1's
  ``compile_extractor`` runs through every gate (AST allowlist,
  smoke runner, #76 validator). Public surface:
  ``FieldMapping`` / ``SpanHandlingRule`` /
  ``ResolvedExtractorPlan`` dataclasses + ``render_extractor_source(plan)
  -> str``. The renderer is the deterministic boundary the LLM
  step in PR 4b.2.2 will plug into; **no LLM call lives here**.
  Generated source carries a top-of-function ``event_type``
  guard that returns an empty result when the incoming event
  doesn't match the plan's declared type, layered with the
  orchestrator's manifest-driven dispatch so a plan/manifest
  mismatch can't silently attach an extractor to the wrong
  event type. Output otherwise matches
  ``extract_bka_decision_event``'s runtime behavior on the BKA
  fixture's sample events. Exercised end-to-end by 39 unit
  tests covering plan validation, the AST gate, the subprocess
  smoke runner, plan-shape variations (no property fields, no
  span handling, single-step paths, deep traversal paths,
  non-dict intermediates at every depth-3 traversal site), and
  wrong-event-type rejection.
- **`bq-agent-sdk binding-validate` CLI** — pre-flight validator that
  checks whether a binding YAML's referenced BigQuery tables
  physically exist with the columns and types the binding requires,
  before extraction wastes ``AI.GENERATE`` tokens. Emits a structured
  JSON report (failures + warnings) and exits 0 / 1 / 2. Supports
  `--strict` to escalate `KEY_COLUMN_NULLABLE` warnings to hard
  failures. See [issue #105](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/105)
  and `docs/ontology/binding-validation.md`.
- **`bq-agent-sdk ontology-build --validate-binding` and
  `--validate-binding-strict`** opt-in flags. Run the binding
  pre-flight before phase 2 (extraction). On any failure, the build
  short-circuits before any `AI.GENERATE` call fires; default-mode
  warnings print to stderr but don't block. The two flags are
  mutually exclusive; both incompatible with the deprecated
  `--spec-path` form because the validator needs the unresolved
  `Ontology` + `Binding` pair.
- **`bq-agent-sdk ontology-build --location`** — BigQuery location
  (e.g. `US`, `EU`) threaded through to `build_ontology_graph()`.
  The Python API has supported `location` since 0.2.3; this adds
  the matching CLI flag.
- **`validate_binding_against_bigquery(...)` Python API** in
  `bigquery_agent_analytics.binding_validation`. Same surface the
  CLI calls: takes `Ontology` + `Binding` + `bq_client`, returns a
  `BindingValidationReport` with `failures` + `warnings` lists and
  an `ok` property. Issue [#105](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/105).
- **`validate_extracted_graph(spec, graph)` Python API** in
  `bigquery_agent_analytics.graph_validation` — ontology-aware
  post-extraction validator that checks an `ExtractedGraph` against
  a `ResolvedGraph`. Returns a `ValidationReport` with typed
  failures classified by `FallbackScope` (`FIELD` / `NODE` /
  `EDGE`) so downstream consumers (notably the compiled-extractor
  runtime in #75) know the smallest safe unit of replacement.
  Twelve failure codes ship: `unknown_entity`, `missing_node_id`,
  `duplicate_node_id`, `missing_key`, `key_mismatch`,
  `unknown_property`, `type_mismatch`, `unsupported_type`,
  `unknown_relationship`, `unresolved_endpoint`,
  `wrong_endpoint_entity`, `missing_endpoint_key`. `EVENT` scope is
  reserved for #75 C2.
  See [issue #76](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/76)
  and `docs/ontology/validation.md`.
- **`validate_extracted_graph_from_ontology(ontology, binding,
  graph)`** — adapter for callers holding upstream
  `Ontology` + `Binding` instead of a `ResolvedGraph`. Resolves
  internally then delegates.
- **Compile-time scaffolding for structured-extractor compilation**
  in `bigquery_agent_analytics.extractor_compilation` and
  [`docs/extractor_compilation_scaffolding.md`](docs/extractor_compilation_scaffolding.md).
  Issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  PR 4b.1 — the deterministic contract layer the LLM-driven
  template fill (PR 4b.2) plugs into. Public surface:
  `compute_fingerprint(...)` over the #75 input tuple,
  `Manifest` with JSON round-trip, `validate_source(...)` returning
  an `AstReport` with stable failure codes (`syntax_error`,
  `disallowed_import`, `disallowed_name`, `disallowed_attribute`,
  `disallowed_async`, `disallowed_generator`, `disallowed_class`,
  `disallowed_scope`, `disallowed_decorator`, `disallowed_default`,
  `disallowed_while`, `disallowed_for_iter`, `disallowed_raise`,
  `disallowed_try`, `disallowed_with`, `disallowed_match`,
  `disallowed_call`, `disallowed_method`, `disallowed_lambda`,
  `disallowed_shadowing`, `top_level_side_effect`) — per-module symbol
  allowlist, no `import x`, no wildcards, no dunder aliases, no
  decorators, no non-constant defaults, no halt/escape constructs.
  `run_smoke_test(...)` returning a `SmokeTestReport` gated on the
  #76 `validate_extracted_graph` validator plus return-shape
  checks (catches `BaseException`, rejects wrong return types,
  requires at least one non-empty result by default).
  `compile_extractor(...) -> CompileResult` runs the end-to-end
  pipeline through a sibling staging directory and atomically
  replaces the target on success — failed re-compiles leave any
  pre-existing valid bundle untouched, and a second compile on
  identical inputs is a cache hit (`result.cache_hit is True`,
  no rewrite). `module_name` / `function_name` are validated as
  Python identifiers up front, so path-traversal-shaped names
  fail before the harness touches the filesystem. **No LLM call
  lives here** — that's PR 4b.2. Runtime loader / orchestrator
  integration is deferred to C2 per the runtime-target RFC.
- **Runtime-target decision recorded for compiled structured
  extractors** in
  [`docs/extractor_compilation_runtime_target.md`](docs/extractor_compilation_runtime_target.md).
  Settles issue [#75](https://github.com/GoogleCloudPlatform/BigQuery-Agent-Analytics-SDK/issues/75)
  P0.2: Phase 1 emits plain Python and runs client-side via the
  existing `run_structured_extractors()` hook in
  `structured_extraction.py:198`. No SQL/UDF translation layer or
  Remote Function deploy surface is taken on for Phase 1; Phase 2
  re-opens the choice for the session-aggregated `AI.GENERATE`
  tier with Option C (SQL / Python UDF) as the primary candidate.
  Unblocks the compile-harness PR.

## [0.2.3] - 2026-04-27

### Fixed

- **LLM-as-Judge AI.GENERATE path now executes against current
  BigQuery.** Earlier versions emitted a table-valued
  ``FROM session_traces, AI.GENERATE(...) AS result`` shape with
  ``output_schema`` and a flat ``model_params`` dict. Current
  ``AI.GENERATE`` is a scalar function that returns a STRUCT;
  the table-valued form raises ``Table-valued function not found``
  and the flat ``model_params`` raises ``does not conform to the
  GenerateContent request body``. Mocked unit tests passed because
  they bypassed real query execution. The SDK now renders a
  ``SELECT AI.GENERATE(...).score, ...`` query with a
  ``generationConfig``-wrapped ``model_params`` and ``output_schema``
  on the scalar form, runs against live BigQuery, and unwraps the
  returned struct's ``score`` / ``justification`` / ``status``
  fields.
- **LLM-as-Judge AI.GENERATE / ML.GENERATE_TEXT now uses the full
  Python prompt template.** Previously both BQ-native paths sent
  only ``prompt_template.split('{trace_text}')[0]`` to BigQuery,
  silently dropping every instruction that followed the
  placeholders — including the per-criterion output-format spec
  the judge model needs to score consistently with the
  API-fallback path. The two BQ paths and the Python API path now
  produce comparable scores against the same prompt.

### Added

- ``evaluators.render_ai_generate_judge_query(...)`` is the new
  entry point that builds the AI.GENERATE batch SQL.
  ``connection_id`` is optional — when omitted the call uses
  end-user credentials; when supplied it inlines the
  ``connection_id =>`` argument so callers can route through a
  service-account-owned connection when their environment
  requires it.
- ``Client.connection_id`` already existed; it is now plumbed
  through to ``_ai_generate_judge`` so a connection set at client
  construction propagates to the judge SQL automatically.
- Live BigQuery integration tests for the LLM-judge AI.GENERATE
  path (``tests/test_ai_generate_judge_live.py``). Skipped by
  default; opt in with ``BQAA_RUN_LIVE_TESTS=1`` plus
  ``PROJECT_ID`` / ``DATASET_ID``. Three tests cover SQL parse
  acceptance, expected result-schema column names, and the
  ``connection_id`` escape hatch when
  ``BQAA_AI_GENERATE_CONNECTION_ID`` is set. Catches the class of
  mock-divergence bug that let the prior broken template ship.
- ``EvaluationReport.details["execution_mode"]`` is now populated
  for LLM-as-Judge runs with one of ``ai_generate``,
  ``ml_generate_text``, ``api_fallback``, or ``no_op`` — matching
  the value space the categorical evaluator already exposes. When
  an earlier tier raised before a later tier succeeded,
  ``details["fallback_reason"]`` carries the chained exception
  messages in attempt order, so CI and dashboards can audit which
  path actually ran.
- ``evaluators.split_judge_prompt_template(prompt_template)`` is
  the helper the SQL paths use to safely substitute the template
  into ``CONCAT()``; exposed publicly for downstream code that
  needs the same shape.
- ``bq-agent-sdk evaluate --exit-code`` FAIL lines now carry a
  bounded ``feedback="…"`` snippet drawn from
  ``SessionScore.llm_feedback`` for LLM-judge failures. The
  snippet collapses internal whitespace to a single space,
  truncates to 120 characters with an ellipsis, and is omitted
  entirely for code-based metrics (which leave ``llm_feedback``
  empty). CI logs now explain *why* the judge said the session
  failed without forcing the reader to chase the JSON output.

### Changed

- ``--strict`` help text and ``SDK.md §4`` clarified to match shipped
  behavior. ``--strict`` is a *visibility* knob — it stamps
  ``details['parse_error']=True`` on AI.GENERATE/ML.GENERATE_TEXT
  judge rows whose ``scores`` dict is empty, and adds a report-level
  ``parse_errors`` counter. It does **not** flip any session's
  pass/fail outcome: both BQ-native judge methods compute ``passed``
  as ``bool(scores) and all(...)``, so empty-scores rows already
  fail without the flag. API-fallback parse errors coerce to
  ``score=0.0``, so they fail as low-score failures rather than
  parse errors. For pass/fail-only CI consumers ``--strict`` is a
  no-op; reach for it when a dashboard needs to tell "no parseable
  score" apart from "low score."

## [0.2.2] - 2026-04-24

### Changed (breaking)

- **Prebuilt `CodeEvaluator` gates now compare raw observed values
  directly against the user-supplied budget.** `CodeEvaluator.latency`,
  `.turn_count`, `.error_rate`, `.token_efficiency`, `.ttft`, and
  `.cost_per_session` return `1.0` when the observed metric is within
  budget and `0.0` otherwise. The previous implementation scored sessions
  on a normalized `1.0 - (observed / budget)` scale against a `0.5` pass
  cutoff, which effectively fired every gate at roughly half the budget
  the user typed (e.g. `latency(threshold_ms=5000)` failed sessions at
  `avg_latency_ms > 2500`). Users relying on the old sub-budget fail
  behavior should lower their budgets to match their intent.
- The scheduled streaming evaluator (`streaming_observability_v1`) uses
  the same raw-budget gate semantics for consistency with the prebuilt
  `CodeEvaluator` factories.

### Added

- `CodeEvaluator.add_metric` accepts `observed_key`, `observed_fn`, and
  `budget` arguments that flow into `SessionScore.details[f"metric_{name}"]`
  for downstream reporting. The CLI uses these to emit readable failure
  lines without re-running the scorer.
- `bq-agent-sdk evaluate --exit-code` now prints a per-session failure
  summary on stderr before exiting non-zero. Each line names the
  session_id, failing metric, observed value, and the budget it blew
  through. Output is capped at the first 10 failing sessions to keep
  CI logs scannable.
- `bq-agent-sdk categorical-eval` gains `--exit-code`,
  `--min-pass-rate`, and `--pass-category METRIC=CATEGORY`
  (repeatable) flags. Declare which classification counts as passing
  per metric, set a minimum pass rate across the run, and fail CI when
  any metric falls below it. Multiple pass categories per metric are
  OR'd together (e.g. `--pass-category tone=positive --pass-category
  tone=neutral`). Missing metric names warn on stderr without failing
  the run so configuration mistakes are visible in CI logs.

## [0.2.1]

- See `git log` for prior changes.
