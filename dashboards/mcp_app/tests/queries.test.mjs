/*
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

// SQL contract tests — assert the metric contract without touching BigQuery.
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  buildDashboardSql,
  buildTraceSql,
  compareSlowestTool,
  MODEL_EXPR,
  PROMPT_TOK_EXPR,
  COMPLETION_TOK_EXPR,
  SECTIONS,
} from "../src/queries.js";

const sql = buildDashboardSql({ table: "`p.d.t`", granularity: "day", agentFilter: false });

test("every section has a query", () => {
  for (const s of SECTIONS) assert.ok(sql[s]?.length > 0, `missing sql for ${s}`);
});

test("every query carries the mandatory partition predicate", () => {
  for (const s of SECTIONS) {
    assert.match(sql[s], /timestamp BETWEEN @start AND @end/, `${s} lacks time predicate`);
  }
});

test("agent filter is parameterized, never interpolated", () => {
  const filtered = buildDashboardSql({ table: "`p.d.t`", granularity: "hour", agentFilter: true });
  // "agents" (the filter's own option list) intentionally ignores the filter
  for (const s of SECTIONS.filter((s) => s !== "agents")) {
    assert.match(filtered[s], /agent = @agent/, `${s} lacks agent param`);
  }
});

test("delegation filters edges by the requested agent after resolution (#8-r5)", () => {
  const filtered = buildDashboardSql({ table: "`p.d.t`", granularity: "day", agentFilter: true });
  assert.match(filtered.delegation, /WHERE parent_agent = @agent OR child_agent = @agent/);
  assert.ok(!sql.delegation.includes("@agent"), "unfiltered delegation must not reference @agent");
});

test("sessions exclude null session ids (#7-r5)", () => {
  assert.match(sql.sessions, /session_id IS NOT NULL/);
});

test("schema aliases cover both producers (canonical ADK + tracing plugin)", () => {
  assert.match(MODEL_EXPR, /\$\.model'/);
  assert.match(MODEL_EXPR, /\$\.model_version/);
  assert.match(PROMPT_TOK_EXPR, /prompt_tokens/);
  assert.match(PROMPT_TOK_EXPR, /prompt_token_count/);
  assert.match(COMPLETION_TOK_EXPR, /completion_tokens/);
  assert.match(COMPLETION_TOK_EXPR, /candidates_token_count/);
});

test("tool stats include separate TOOL_ERROR failure events", () => {
  assert.match(sql.tools, /'TOOL_COMPLETED', 'TOOL_ERROR'/);
  assert.ok(sql.tools.includes(ERROR_EXPR), "tools must use the canonical error predicate");
});

test("model comparison includes canonical LLM_ERROR events and exact sums", () => {
  assert.match(sql.models, /'LLM_RESPONSE', 'LLM_ERROR'/);
  assert.ok(sql.models.includes(`${ERROR_EXPR} AS failed,`), "models must use the canonical error predicate");
  // latency/token averages must come from successful responses only
  assert.match(sql.models, /IF\(event_type = 'LLM_RESPONSE'/);
  // cost needs exact sums, never average × attempts
  assert.match(sql.models, /SUM\(prompt_tokens\)/);
  assert.match(sql.models, /SUM\(completion_tokens\)/);
});

test("top sessions expose drillable trace ids", () => {
  assert.match(sql.sessions, /ARRAY_AGG\(DISTINCT trace_id IGNORE NULLS LIMIT 3\)/);
});

test("granularity switches the bucket truncation", () => {
  const hourly = buildDashboardSql({ table: "`p.d.t`", granularity: "hour", agentFilter: false });
  assert.match(hourly.timeseries, /TIMESTAMP_TRUNC\(timestamp, HOUR\)/);
  assert.match(sql.timeseries, /TIMESTAMP_TRUNC\(timestamp, DAY\)/);
});

test("trace query is parameterized and time-bounded", () => {
  const t = buildTraceSql("`p.d.t`");
  assert.match(t, /trace_id = @trace_id/);
  assert.match(t, /timestamp BETWEEN @start AND @end/);
});

// ---- widget contract (parity: measure × dimension × filters)

import { buildWidgetSql, buildErrorTracesSql, WIDGET_MEASURES, WIDGET_DIMENSIONS, widgetSpecError, COST_BUCKETS_ROW_LIMIT } from "../src/queries.js";

test("widget: unknown measure/dimension/filter is rejected", () => {
  assert.throws(() => buildWidgetSql("`p.d.t`", { measure: "nope", dimension: "time" }));
  assert.throws(() => buildWidgetSql("`p.d.t`", { measure: "events", dimension: "nope" }));
  assert.throws(() =>
    buildWidgetSql("`p.d.t`", { measure: "events", dimension: "time", filters: { evil: "x" } }),
  );
});

test("widget: filter values bind as parameters, never interpolated", () => {
  const evil = "x'; DROP TABLE users; --";
  // (r19: p95_latency_ms no longer accepts a status filter — use a measure
  // whose population supports both filters; the binding contract is the same)
  const w = buildWidgetSql("`p.d.t`", {
    measure: "events",
    dimension: "model",
    filters: { agent: evil, status: "ERROR" },
  });
  assert.ok(!w.sql.includes(evil), "filter value leaked into SQL");
  assert.match(w.sql, /agent = @f_agent/);
  // #3(r20): the status filter resolves to the canonical error predicate —
  // no parameter, no raw-column equality
  assert.match(w.sql, /ENDS_WITH\(event_type, '_ERROR'\)/);
  assert.equal(w.filterParams.f_agent, evil);
  assert.equal(w.filterParams.f_status, undefined, "status never becomes a raw parameter");
});

test("widget: time dimension buckets and orders by time; categorical clamps limit", () => {
  const t = buildWidgetSql("`p.d.t`", { measure: "events", dimension: "time", granularity: "hour" });
  assert.match(t.sql, /TIMESTAMP_TRUNC\(timestamp, HOUR\)/);
  assert.match(t.sql, /ORDER BY dim ASC/);
  const c = buildWidgetSql("`p.d.t`", { measure: "tool_calls", dimension: "tool", limit: 5000 });
  assert.match(c.sql, /ORDER BY value DESC/);
  assert.match(c.sql, /LIMIT 100/);
});

test("widget registries expose labels for every key", () => {
  for (const m of Object.values(WIDGET_MEASURES)) assert.ok(m.label && m.sql && m.unit);
  for (const d of Object.values(WIDGET_DIMENSIONS)) assert.ok(d.label);
});

test("dashboard includes parity sections: prev_overview, hitl, delegation", () => {
  assert.ok(SECTIONS.includes("prev_overview"));
  assert.ok(SECTIONS.includes("hitl"));
  assert.ok(SECTIONS.includes("delegation"));
  assert.match(sql.hitl, /HITL_%_REQUEST/);
  assert.match(sql.hitl, /HITL_%COMPLETED/);
  assert.match(sql.delegation, /parent_span_id = b\.span_id/);
  assert.match(sql.overview, /MAX\(timestamp\)/);
});

test("error-traces query is parameterized and errors-only", () => {
  const t = buildErrorTracesSql("`p.d.t`");
  assert.match(t, /status = 'ERROR'/);
  assert.match(t, /LIMIT @limit/);
  assert.match(t, /timestamp BETWEEN @start AND @end/);
});


// ---- fresh-review fixes: canonical errors, budget, delegation, sessions

import { ERROR_EXPR, isErrorEvent, splitBudget } from "../src/queries.js";

test("trace errors match the SQL message, status and event signals (#636)", () => {
  for (const message of [null, "", "  ", " <NA> ", "NaN", "nat", " NONE ", "Null",
    "\u0085None\u0085", "\uFEFFNone\uFEFF", "none!", "null pointer", "0"]) {
    const meaningful = ["\uFEFFNone\uFEFF", "none!", "null pointer", "0"].includes(message);
    for (const [event_type, status, expected] of [
      ["TOOL_COMPLETED", "OK", meaningful],
      ["LLM_RESPONSE", null, meaningful],
      ["TOOL_ERROR", "OK", true],
      ["LLM_RESPONSE", "ERROR", true],
    ]) {
      assert.equal(isErrorEvent({ event_type, status, error_message: message }), expected, JSON.stringify({ event_type, status, message }));
    }
  }
});

test("one canonical error predicate is used on every surface (#10)", () => {
  // Match the SDK's null-safe ERROR_SQL_PREDICATE, including blank and placeholder messages (#636).
  assert.equal(
    ERROR_EXPR,
    "(COALESCE(ENDS_WITH(event_type, '_ERROR'), FALSE) OR COALESCE(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), FALSE) OR COALESCE(status = 'ERROR', FALSE))",
  );
  for (const section of ["overview", "timeseries"]) {
    assert.ok(sql[section].includes(`COUNTIF(${ERROR_EXPR}) AS errors,`), `${section} must count errors`);
  }
  assert.ok(sql.tools.includes(`${ERROR_EXPR} AS failed`));
  assert.ok(sql.models.includes(`${ERROR_EXPR} AS failed,`));
  assert.ok(buildErrorTracesSql("`p.d.t`").includes(ERROR_EXPR));
  assert.ok(WIDGET_MEASURES.errors.sql.includes(ERROR_EXPR));
  assert.ok(WIDGET_MEASURES.tool_failures.sql.includes(ERROR_EXPR));
});

test("refresh budget splits exactly and respects BigQuery's 10 MiB per-query floor", () => {
  assert.equal(splitBudget(2_000_000_000, 10), 200_000_000);
  assert.equal(splitBudget(2_000_000_000, 10) * 10 <= 2_000_000_000, true);
  // exact boundary: 10 x 10,485,760 is the smallest valid refresh budget
  assert.equal(splitBudget(10 * 10_485_760, 10), 10_485_760);
  assert.throws(() => splitBudget(10 * 10_485_760 - 1, 10), /minimum/);
  assert.throws(() => splitBudget(10_000_000, 10), /minimum/);
});

test("delegation deduplicates spans before joining (#11)", () => {
  assert.match(sql.delegation, /GROUP BY trace_id, span_id/);
  assert.match(sql.delegation, /ANY_VALUE\(agent\)/);
  assert.match(sql.delegation, /a\.parent_span_id = b\.span_id/);
});

test("top sessions aggregate whole sessions, models as a label (#28)", () => {
  assert.match(sql.sessions, /GROUP BY session_id\n/);
  assert.ok(!/GROUP BY session_id, model_id/.test(sql.sessions));
  assert.match(sql.sessions, /STRING_AGG\(DISTINCT model_id/);
});

test("trace query limit is parameterized for truncation detection (#23)", () => {
  assert.match(buildTraceSql("`p.d.t`"), /LIMIT @limit/);
});

import { buildTracesListSql } from "../src/queries.js";

test("agent filter selects traces by membership, never truncates them (#2-r13)", () => {
  const sql = buildTracesListSql("`p.d.t`", { agentFilter: true });
  assert.match(sql, /trace_id IN \(/, "membership is a subquery over whole traces");
  assert.match(sql, /SELECT DISTINCT trace_id FROM `p\.d\.t`/);
  // the OUTER aggregation must see every event of a qualifying trace
  const outerWhere = sql.slice(0, sql.indexOf("GROUP BY"));
  const outerTop = outerWhere.replace(/AND trace_id IN \([\s\S]*?\)/, "");
  assert.ok(!/AND agent = @agent/.test(outerTop), "no event-level agent filter outside the membership subquery");
  // errors_only evaluates over the whole scoped trace
  const errSql = buildTracesListSql("`p.d.t`", { agentFilter: true, errorsOnly: true });
  assert.match(errSql, /HAVING COUNTIF/);
  // both queries keep the partition predicate in every scan
  for (const q of [sql, errSql]) {
    const scans = q.split("FROM `p.d.t`").length - 1;
    const bounds = q.split("timestamp BETWEEN @start AND @end").length - 1;
    assert.equal(bounds, scans, "every table scan is partition-bounded");
  }
});


import { buildDashboardSql as buildAllSections } from "../src/queries.js";

test("LLM calls means attempts on every surface (#3-r15)", () => {
  assert.match(WIDGET_MEASURES.llm_calls.sql, /IN \('LLM_RESPONSE', 'LLM_ERROR'\)/, "Explore counts attempts");
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.timeseries, /COUNTIF\(event_type IN \('LLM_RESPONSE', 'LLM_ERROR'\)\) AS llm_calls/, "overview timeseries counts attempts");
  assert.match(sections.models, /IN \('LLM_RESPONSE', 'LLM_ERROR'\)/, "model comparison already counts attempts");
  // averages keep response-only denominators — an errored call has no tokens
  assert.match(WIDGET_MEASURES.total_tokens.sql, /event_type = 'LLM_RESPONSE'/);
});

test("token denominators use responses, never attempts (#2-r16)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(
    sections.timeseries,
    /AS llm_responses/,
    "the timeseries carries a distinct response count for token math",
  );
  // with the reviewer's 10-attempt/2-response fixture: 2000 tokens over 2
  // responses is 1000/response — the UI divides by llm_responses, and the
  // SQL proves the two populations are distinct columns
  assert.match(sections.timeseries, /IN \('LLM_RESPONSE', 'LLM_ERROR'\)\) AS llm_calls/);
});

import { SUCCESSFUL_LLM_RESPONSE_EXPR } from "../src/queries.js";

test("success metrics exclude errored LLM_RESPONSE rows (#1-r17)", () => {
  assert.equal(SUCCESSFUL_LLM_RESPONSE_EXPR, `(event_type = 'LLM_RESPONSE' AND NOT ${ERROR_EXPR})`);
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  // the response count, latency quantiles, and latency population all use it
  assert.ok(sections.timeseries.includes(`COUNTIF(${SUCCESSFUL_LLM_RESPONSE_EXPR}) AS llm_responses`));
  assert.ok(!/WHERE event_type = 'LLM_RESPONSE' AND/.test(sections.latency), "latency population is successful-only");
  assert.ok(sections.latency.includes(SUCCESSFUL_LLM_RESPONSE_EXPR));
  // token SUMS deliberately remain billed (all response rows) — cost truth
  assert.match(sections.timeseries, /IF\(event_type = 'LLM_RESPONSE',\n\s+COALESCE\(CAST/);
});

test("error samples aggregate only error rows (#2-r17)", () => {
  const sql = buildErrorTracesSql("`p.d.t`");
  assert.ok(sql.includes(`STRING_AGG(DISTINCT IF(${ERROR_EXPR},`));
  assert.ok(sql.includes("SUBSTR(IF(LOWER(TRIM(error_message)) NOT IN ('', '<na>', 'nan', 'nat', 'none', 'null'), error_message, event_type)"));
  // agents/counts still aggregate over the WHOLE trace (membership subquery intact)
  assert.match(sql, /STRING_AGG\(DISTINCT agent LIMIT 5\)/);
});

test("token averages use successful numerators; sums stay billed (#1-r18)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  // the timeseries carries BOTH populations: billed sums for cost, ok sums
  // for the per-response average — on the review fixture (one OK response
  // with 1,100 tokens, one errored response with 950), the tile divides
  // 1,100 by 1 response, not 2,050 by 1
  assert.match(sections.timeseries, /AS ok_prompt_tokens/);
  assert.match(sections.timeseries, /AS ok_completion_tokens/);
  const okPrompt = `SUM(IF(${SUCCESSFUL_LLM_RESPONSE_EXPR}, COALESCE(CAST(${PROMPT_TOK_EXPR} AS INT64), 0), 0)), 0) AS ok_prompt_tokens`;
  assert.ok(sections.timeseries.replace(/\s+/g, " ").includes(okPrompt), "ok sums are gated on the success predicate");
  // model token AVERAGES read the ok columns; the billed SUMS remain
  assert.match(sections.models, /AVG\(ok_total_tokens\)/);
  assert.match(sections.models, /AVG\(ok_prompt_tokens\)/);
  assert.match(sections.models, /SUM\(prompt_tokens\)/, "cost totals keep billed truth");
  assert.ok(!/AVG\(total_tokens\)/.test(sections.models), "no average over the billed population remains");
});

// ---- nineteenth-review

test("incompatible widget specs are rejected before execution (#1-r19)", () => {
  // the EXACT live repro: p95 LLM latency grouped by tool, filtered to errors —
  // 3.9MB scanned for six all-null rows
  assert.throws(
    () => buildWidgetSql("`p.d.t`", { measure: "p95_latency_ms", dimension: "tool", filters: { status: "ERROR" } }),
    /cannot be grouped by "tool"/,
  );
  assert.throws(
    () => buildWidgetSql("`p.d.t`", { measure: "p95_latency_ms", dimension: "time", filters: { status: "ERROR" } }),
    /cannot be filtered by "status"/,
  );
  assert.throws(
    () => buildWidgetSql("`p.d.t`", { measure: "tool_calls", dimension: "model" }),
    /cannot be grouped by "model"/,
  );
  // the ADVERTISED question is answerable by the tool-latency population
  const w = buildWidgetSql("`p.d.t`", { measure: "tool_p95_latency_ms", dimension: "tool", filters: { status: "ERROR" } });
  assert.match(w.sql, /TOOL_COMPLETED', 'TOOL_ERROR'/);
  assert.match(w.sql, /ENDS_WITH\(event_type, '_ERROR'\)/, "errors filter by the CANONICAL predicate (#3-r20)");
  // validator is exported for every surface
  assert.equal(widgetSpecError({ measure: "events", dimension: "tool", filters: {} }), null);
  assert.match(widgetSpecError({ measure: "avg_ttft_ms", dimension: "status", filters: {} }) ?? "", /supports/);
});

test("latency and token metrics carry their own denominators (#2-r19)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.latency, /COUNT\(total_latency_ms\) AS latency_samples/);
  assert.match(sections.latency, /COUNT\(ttft_ms\) AS ttft_samples/);
  assert.match(sections.timeseries, /AS token_samples/);
});

test("cost buckets carry billed tokens per bucket AND model (#3-r19)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: true });
  assert.ok(sections.cost_buckets, "the section exists");
  assert.match(sections.cost_buckets, /GROUP BY ts, model_id/);
  assert.match(sections.cost_buckets, /timestamp BETWEEN @start AND @end/);
  assert.match(sections.cost_buckets, /agent = @agent/, "scope-aware like every section");
});

// ---- twentieth-review

test("status=ERROR matches canonical errors; status=OK excludes them (#3-r20)", () => {
  const err = buildWidgetSql("`p.d.t`", { measure: "tool_calls", dimension: "tool", filters: { status: "ERROR" } });
  // a TOOL_ERROR row with a NULL status column MUST match: the predicate
  // covers event type, status, and error_message — not the raw column
  assert.match(err.sql, /ENDS_WITH\(event_type, '_ERROR'\)/);
  assert.ok(err.sql.includes(ERROR_EXPR));
  const ok = buildWidgetSql("`p.d.t`", { measure: "tool_calls", dimension: "tool", filters: { status: "OK" } });
  // #2(r21): NOT(NULL) is NULL in GoogleSQL — OK must be the NULL-SAFE
  // complement so OK + ERROR covers the whole population
  assert.match(ok.sql, /NOT COALESCE\(/);
  assert.match(ok.sql, /, FALSE\)/);
  assert.throws(
    () => buildWidgetSql("`p.d.t`", { measure: "events", dimension: "time", filters: { status: "WEIRD" } }),
    /accepts OK or ERROR/,
  );
});

test("cost buckets keep real model identity with a detectable bound (#3-r21)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  // #3(r21): folding tail models discarded their configured price-book rates —
  // every model row survives to the client, and a hit row bound is DETECTED
  // (exactly COST_BUCKETS_ROW_LIMIT rows) so the trend goes unavailable
  // instead of publishing a partial series
  assert.ok(!sections.cost_buckets.includes("(other models)"), "no folding — identity survives to pricing");
  assert.match(sections.cost_buckets, /GROUP BY ts, model_id/);
  assert.match(sections.cost_buckets, new RegExp(`LIMIT ${COST_BUCKETS_ROW_LIMIT + 1}`), "cap+1 makes overflow observable (#1-r22)");
  assert.equal(typeof COST_BUCKETS_ROW_LIMIT, "number");
});

test("the refresh budget floor derives from the section count (#4-r20)", () => {
  // the boundary is SECTIONS.length x 10 MiB — never a hard-coded byte count
  assert.equal(SECTIONS.length, 11);
  assert.equal(splitBudget(SECTIONS.length * 10_485_760, SECTIONS.length), 10_485_760);
  assert.throws(() => splitBudget(SECTIONS.length * 10_485_760 - 1, SECTIONS.length), /minimum/);
});

import { applyCostBucketBound } from "../src/queries.js";

test("cost truncation is measured, not inferred (#1-r22)", () => {
  const rows = (n) => Array.from({ length: n }, (_, i) => ({ ts: `t${i}` }));
  // cap-1: complete, trusted
  const under = applyCostBucketBound(rows(COST_BUCKETS_ROW_LIMIT - 1));
  assert.equal(under.truncated, false);
  assert.equal(under.rows.length, COST_BUCKETS_ROW_LIMIT - 1);
  // exactly cap: COMPLETE — the r21 length sentinel wrongly rejected this
  const exact = applyCostBucketBound(rows(COST_BUCKETS_ROW_LIMIT));
  assert.equal(exact.truncated, false);
  assert.equal(exact.rows.length, COST_BUCKETS_ROW_LIMIT);
  // cap+1: overflow is a measured FACT, rows bounded to the cap
  const over = applyCostBucketBound(rows(COST_BUCKETS_ROW_LIMIT + 1));
  assert.equal(over.truncated, true);
  assert.equal(over.rows.length, COST_BUCKETS_ROW_LIMIT);
  // and the query fetches cap+1 so the overflow is observable
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.cost_buckets, new RegExp(`LIMIT ${COST_BUCKETS_ROW_LIMIT + 1}`));
});

import {
  applyModelBound,
  MODELS_ROW_LIMIT,
  extractToolStats,
  extractLatencyStats,
  extractHitlStats,
  extractDelegationStats,
} from "../src/queries.js";

test("model breakdown is bounded with measured overflow (#4-r24)", () => {
  const rows = (n) => Array.from({ length: n }, (_, i) => ({ model_id: `m${i}` }));
  assert.equal(applyModelBound(rows(MODELS_ROW_LIMIT)).truncated, false, "exactly cap is complete");
  const over = applyModelBound(rows(MODELS_ROW_LIMIT + 1));
  assert.equal(over.truncated, true);
  assert.equal(over.rows.length, MODELS_ROW_LIMIT);
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.models, new RegExp(`LIMIT ${MODELS_ROW_LIMIT + 1}`), "cap+1 makes overflow observable");
});

// ---- #636: pre-LIMIT totals and HITL 1-to-1 chronological pairing

test("capped sections compute window totals before LIMIT 30 (#636)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.tools, /SUM\(total_calls\) OVER \(\) AS _window_total_calls/);
  assert.match(sections.tools, /SUM\(failures\) OVER \(\) AS _window_total_failures/);
  assert.match(sections.tools, /COUNT\(\*\) OVER \(\) AS _window_total_groups/);
  const toolTieSql =
    "CASE WHEN tool_name IS NULL THEN 1 ELSE 0 END ASC, COALESCE\\(tool_name, ''\\) ASC, CASE WHEN tool_origin IS NULL THEN 1 ELSE 0 END ASC, COALESCE\\(tool_origin, ''\\) ASC";
  assert.match(sections.tools, new RegExp(`FIRST_VALUE\\(tool_name\\) OVER \\(ORDER BY p95_latency_ms DESC NULLS LAST, total_calls DESC, ${toolTieSql}\\) AS _window_slowest_tool`));
  assert.match(sections.tools, new RegExp(`FIRST_VALUE\\(tool_origin\\) OVER \\(ORDER BY p95_latency_ms DESC NULLS LAST, total_calls DESC, ${toolTieSql}\\) AS _window_slowest_tool_origin`));
  assert.match(sections.tools, /MAX\(p95_latency_ms\) OVER \(\) AS _window_slowest_p95_ms/);
  assert.match(sections.tools, /SAFE_DIVIDE\(COUNTIF\(failed\), COUNT\(\*\)\) AS fail_rate_ratio/);
  assert.match(sections.tools, new RegExp(`FIRST_VALUE\\(tool_name\\) OVER \\(ORDER BY fail_rate_ratio DESC, failures DESC, total_calls DESC, ${toolTieSql}\\) AS _window_worst_tool`));
  assert.match(sections.tools, new RegExp(`FIRST_VALUE\\(tool_origin\\) OVER \\(ORDER BY fail_rate_ratio DESC, failures DESC, total_calls DESC, ${toolTieSql}\\) AS _window_worst_tool_origin`));
  assert.match(sections.tools, /ROUND\(MAX\(fail_rate_ratio\) OVER \(\) \* 100, 2\) AS _window_worst_fail_rate_pct/);
  assert.match(sections.tools, new RegExp(`FIRST_VALUE\\(total_calls\\) OVER \\(ORDER BY fail_rate_ratio DESC, failures DESC, total_calls DESC, ${toolTieSql}\\) AS _window_worst_tool_calls`));
  assert.match(sections.latency, /SUM\(calls\) OVER \(\) AS _window_total_calls/);
  assert.match(sections.latency, /ROUND\(SAFE_DIVIDE\(SUM\(sum_total_ms\) OVER \(\), SUM\(latency_samples\) OVER \(\)\), 0\) AS _window_avg_total_ms/);
  assert.match(sections.latency, /ROUND\(SAFE_DIVIDE\(SUM\(sum_ttft_ms\) OVER \(\), SUM\(ttft_samples\) OVER \(\)\), 0\) AS _window_avg_ttft_ms/);
  assert.match(sections.latency, /COUNT\(\*\) OVER \(\) AS _window_total_groups/);
  assert.match(sections.hitl, /SUM\(total_requests\) OVER \(\) AS _window_total_requests/);
  assert.match(sections.hitl, /SUM\(completed\) OVER \(\) AS _window_total_completed/);
  assert.match(sections.hitl, /COUNT\(\*\) OVER \(\) AS _window_total_groups/);
  assert.match(sections.delegation, /SUM\(delegation_count\) OVER \(\) AS _window_total_delegations/);
  assert.match(sections.delegation, /COUNT\(\*\) OVER \(\) AS _window_total_pairs/);
});

test("extract*Stats preserves pre-LIMIT totals and strips internal _window_* columns (#636)", () => {
  const toolRes = extractToolStats([
    {
      tool_name: "busy_tool",
      tool_origin: "builtin",
      total_calls: 100,
      failures: 0,
      fail_rate_pct: 0,
      avg_latency_ms: 100,
      p95_latency_ms: 200,
      _window_total_calls: 103,
      _window_total_failures: 3,
      _window_total_groups: 31,
      _window_slowest_tool: "tail_slow_tool",
      _window_slowest_p95_ms: 8500,
      _window_worst_tool: "tail_failing_tool",
      _window_worst_fail_rate_pct: 100,
      _window_worst_tool_calls: 3,
    },
  ]);
  assert.equal(toolRes.totals.total_calls, 103);
  assert.equal(toolRes.totals.failures, 3);
  assert.equal(toolRes.totals.total_groups, 31);
  assert.equal(toolRes.totals.slowest_tool, "tail_slow_tool");
  assert.equal(toolRes.totals.slowest_p95_ms, 8500);
  assert.equal(toolRes.totals.worst_tool, "tail_failing_tool");
  assert.equal(toolRes.totals.worst_fail_rate_pct, 100);
  assert.equal(toolRes.totals.worst_tool_calls, 3);
  assert.ok(!Object.keys(toolRes.rows[0]).some((k) => k.startsWith("_window_")), "internal columns must be stripped");

  const latRes = extractLatencyStats([
    {
      agent: "a", model_id: "m", calls: 10, latency_samples: 10, ttft_samples: 10,
      avg_total_ms: 500, avg_ttft_ms: 100, p50_total_ms: 400, p95_total_ms: 900, p99_total_ms: 1200,
      _window_total_calls: 400, _window_avg_total_ms: 280, _window_avg_ttft_ms: 65, _window_total_groups: 35,
    },
  ]);
  assert.deepEqual(latRes.totals, { total_calls: 400, avg_total_ms: 280, avg_ttft_ms: 65, total_groups: 35 });
  assert.ok(!Object.keys(latRes.rows[0]).some((k) => k.startsWith("_window_")));

  const hitlRes = extractHitlStats([
    {
      agent: "a", request_type: "CONFIRMATION", total_requests: 5, completed: 4, avg_wait_sec: 10, max_wait_sec: 20,
      _window_total_requests: 40, _window_total_completed: 25, _window_total_groups: 32,
    },
  ]);
  assert.deepEqual(hitlRes.totals, { total_requests: 40, completed: 25, total_groups: 32 });
  assert.ok(!Object.keys(hitlRes.rows[0]).some((k) => k.startsWith("_window_")));

  const delRes = extractDelegationStats([
    {
      parent_agent: "p", child_agent: "c", delegation_count: 10, unique_traces: 5,
      _window_total_delegations: 99, _window_total_pairs: 33,
    },
  ]);
  assert.deepEqual(delRes.totals, { total_delegations: 99, total_pairs: 33 });
  assert.ok(!Object.keys(delRes.rows[0]).some((k) => k.startsWith("_window_")));
});

test("HITL pairing enforces 1-to-1 chronological matching and filters agent only after pairing (#636)", () => {
  const sections = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false });
  assert.match(sections.hitl, /WITH raw_hitl AS \(/);
  assert.match(sections.hitl, /valid_completions AS \(/);
  assert.match(sections.hitl, /prev_balance > CASE WHEN prev_min_raw < 0 THEN prev_min_raw ELSE 0 END/);
  assert.match(sections.hitl, /AND r\.seq = c\.seq/);
  assert.match(sections.hitl, /AND c\.completion_time >= r\.request_time/);
  assert.ok(!sections.hitl.includes("@agent"), "unfiltered HITL must not reference @agent");
  // Every scan keeps the partition predicate
  const scans = sections.hitl.split("FROM `p.d.t`").length - 1;
  const bounds = sections.hitl.split("timestamp BETWEEN @start AND @end").length - 1;
  assert.equal(scans, 1, "HITL pairing reads agent_events in a single partition-bounded scan");
  assert.equal(bounds, scans, "every HITL table scan must carry the partition predicate");

  // Agent-filtered HITL must pair over the full window first, then filter r.agent = @agent before grouping.
  const filtered = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: true }).hitl;
  const rawHitlBody = filtered.slice(filtered.indexOf("WITH raw_hitl AS"), filtered.indexOf("ordered AS"));
  assert.ok(!rawHitlBody.includes("@agent"), "raw_hitl must not filter by @agent before pairing");
  const joinIdx = filtered.indexOf("LEFT JOIN valid_completions c");
  const filterIdx = filtered.indexOf("WHERE r.agent = @agent");
  const groupIdx = filtered.indexOf("GROUP BY r.agent, r.request_type");
  assert.ok(joinIdx > 0 && filterIdx > joinIdx && groupIdx > filterIdx, "r.agent = @agent must run after LEFT JOIN and before GROUP BY");
});

import { DatabaseSync } from "node:sqlite";

function runHitlSqlAgainstRows(events, opts = {}) {
  const { start = "2026-08-06T00:00:00Z", end = "2026-08-07T00:00:00Z", agent = null } =
    typeof opts === "string" ? { start: opts } : opts;
  const db = new DatabaseSync(":memory:");
  db.function("REGEXP_EXTRACT", (str, pattern) => {
    if (str == null || pattern == null) return null;
    const m = new RegExp(String(pattern)).exec(String(str));
    return m ? (m[1] ?? m[0]) : null;
  });
  db.function("TIMESTAMP_DIFF_SEC", (a, b) => {
    if (a == null || b == null) return null;
    return Math.trunc((Date.parse(String(a)) - Date.parse(String(b))) / 1000);
  });
  db.exec(`
    CREATE TABLE agent_events (
      session_id TEXT,
      invocation_id TEXT,
      agent TEXT,
      event_type TEXT,
      timestamp TEXT
    );
  `);
  const ins = db.prepare(
    "INSERT INTO agent_events (session_id, invocation_id, agent, event_type, timestamp) VALUES (?, ?, ?, ?, ?)",
  );
  for (const e of events) {
    ins.run(e.session_id ?? null, e.invocation_id ?? null, e.agent ?? null, e.event_type, e.timestamp);
  }
  const agentFilter = agent != null;
  const rawSql = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter }).hitl;
  // Translate only BigQuery-only syntax tokens while executing the actual CTEs and window logic.
  const sqliteSql = rawSql
    .replaceAll("`p.d.t`", "agent_events")
    .replaceAll("r'^HITL_([A-Z]+)_'", "'^HITL_([A-Z]+)_'")
    .replace(/COUNTIF\(([^)]+)\)/g, "SUM(CASE WHEN $1 THEN 1 ELSE 0 END)")
    .replace(/TIMESTAMP_DIFF\(([^,]+),\s*([^,]+),\s*SECOND\)/g, "TIMESTAMP_DIFF_SEC($1, $2)")
    .replaceAll("@start", ":start")
    .replaceAll("@end", ":end")
    .replaceAll("@agent", ":agent");
  try {
    const params = agentFilter ? { start, end, agent } : { start, end };
    return db.prepare(sqliteSql).all(params);
  } finally {
    db.close();
  }
}

test("HITL SQL result-based pairing handles retries, duplicates, predating completions, NULL keys, and >30 groups (#636)", () => {
  const ts = (sec) => new Date(Date.parse("2026-08-06T00:00:00Z") + sec * 1000).toISOString();

  // 1. Retried duplicate completion at same timestamp (PR #948 review repro):
  //    R@10s, C@12s, C@12s (retry), R@30s, C@35s -> 2 of 2 completed (avg 3.5s, max 5s)
  const retrySame = runHitlSqlAgainstRows([
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST_COMPLETED", timestamp: ts(12) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST_COMPLETED", timestamp: ts(12) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(30) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(35) },
  ]);
  assert.equal(retrySame.length, 1);
  assert.equal(retrySame[0].total_requests, 2);
  assert.equal(retrySame[0].completed, 2, "retried completion for req 1 must not consume req 2's ordinal");
  assert.equal(retrySame[0].avg_wait_sec, 3.5);
  assert.equal(retrySame[0].max_wait_sec, 5);

  // 2. Retried completion at a later timestamp before req 2: R@10s, C@12s, C@15s, R@30s, C@35s -> 2 of 2
  const retryLater = runHitlSqlAgainstRows([
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_INPUT_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(12) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(15) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_INPUT_REQUEST", timestamp: ts(30) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(35) },
  ]);
  assert.equal(retryLater[0].total_requests, 2);
  assert.equal(retryLater[0].completed, 2);
  assert.equal(retryLater[0].avg_wait_sec, 3.5);

  // 3. Two requests, one completion: R@10s, R@20s, C@25s -> 1 of 2 (never 2 of 2)
  const twoReqOneComp = runHitlSqlAgainstRows([
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(20) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(25) },
  ]);
  assert.equal(twoReqOneComp[0].total_requests, 2);
  assert.equal(twoReqOneComp[0].completed, 1);
  assert.equal(twoReqOneComp[0].avg_wait_sec, 15);

  // 4. Concurrent requests + surplus retry + later request:
  //    R@10s, R@20s, C@25s x3, R@40s, C@45s -> 3 of 3
  const concurrentSurplus = runHitlSqlAgainstRows([
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(20) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(25) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(25) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(25) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(40) },
    { session_id: "s1", invocation_id: "inv1", agent: "coder", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(45) },
  ]);
  assert.equal(concurrentSurplus[0].total_requests, 3);
  assert.equal(concurrentSurplus[0].completed, 3);

  // 5. Predating completion before first request + unanswered request + NULL key isolation
  const edgeCases = runHitlSqlAgainstRows([
    // predating completion before R@10s + valid C@12s -> 1 of 1 (wait 2s)
    { session_id: "s1", invocation_id: "inv-pre", agent: "a1", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(5) },
    { session_id: "s1", invocation_id: "inv-pre", agent: "a1", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv-pre", agent: "a1", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(12) },
    // only predating completion -> 0 of 1 (never negative wait)
    { session_id: "s1", invocation_id: "inv-only-pre", agent: "a2", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(5) },
    { session_id: "s1", invocation_id: "inv-only-pre", agent: "a2", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    // NULL invocation_id must never pair
    { session_id: "s1", invocation_id: null, agent: "a3", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: null, agent: "a3", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(15) },
  ]);
  const byAgent = Object.fromEntries(edgeCases.map((r) => [r.agent, r]));
  assert.equal(byAgent.a1.completed, 1);
  assert.equal(byAgent.a1.avg_wait_sec, 2);
  assert.equal(byAgent.a2.completed, 0);
  assert.equal(byAgent.a2.avg_wait_sec, null);
  assert.equal(byAgent.a3.total_requests, 1);
  assert.equal(byAgent.a3.completed, 0);

  // 6. >30 groups: LIMIT 30 caps rows while _window_* totals cover all 32 groups
  const manyEvents = [];
  for (let i = 0; i < 32; i++) {
    manyEvents.push({
      session_id: `s-${i}`,
      invocation_id: `inv-${i}`,
      agent: `agent-${String(i).padStart(2, "0")}`,
      event_type: "HITL_CONFIRMATION_REQUEST",
      timestamp: ts(10),
    });
    if (i < 20) {
      manyEvents.push({
        session_id: `s-${i}`,
        invocation_id: `inv-${i}`,
        agent: `agent-${String(i).padStart(2, "0")}`,
        event_type: "HITL_CONFIRMATION_COMPLETED",
        timestamp: ts(15),
      });
    }
  }
  const capped = runHitlSqlAgainstRows(manyEvents);
  assert.equal(capped.length, 30);
  assert.equal(capped[0]._window_total_requests, 32);
  assert.equal(capped[0]._window_total_completed, 20);
  assert.equal(capped[0]._window_total_groups, 32);
});

test("HITL SQL keeps per-agent counts and wait times identical between All Agents and single-agent views (#636)", () => {
  const ts = (sec) => new Date(Date.parse("2026-08-06T00:00:00Z") + sec * 1000).toISOString();

  // Parallel agents sharing (session_id, invocation_id, request_type):
  // - alpha requests at t=10s, beta requests at t=12s, one completion arrives at t=15s (logged on beta).
  // - All Agents pairs the completion with alpha (seq=1, wait=5s) and leaves beta 0/1 (wait=null).
  // - Selecting beta MUST keep beta at 0/1 (null wait) instead of stealing alpha's completion;
  //   selecting alpha MUST keep alpha at 1/1 (5s wait) even though the completion event had agent='beta'.
  const sharedInvocationEvents = [
    { session_id: "s1", invocation_id: "inv-par", agent: "alpha", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv-par", agent: "beta", event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(12) },
    { session_id: "s1", invocation_id: "inv-par", agent: "beta", event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(15) },
    // Second shared invocation with retry + cross-agent completion
    { session_id: "s2", invocation_id: "inv-par2", agent: "alpha", event_type: "HITL_INPUT_REQUEST", timestamp: ts(20) },
    { session_id: "s2", invocation_id: "inv-par2", agent: "coordinator", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(24) },
    { session_id: "s2", invocation_id: "inv-par2", agent: "coordinator", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(24) },
    { session_id: "s2", invocation_id: "inv-par2", agent: "beta", event_type: "HITL_INPUT_REQUEST", timestamp: ts(30) },
    { session_id: "s2", invocation_id: "inv-par2", agent: "coordinator", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(36) },
  ];

  const allRows = runHitlSqlAgainstRows(sharedInvocationEvents);
  const byKey = (rows) =>
    Object.fromEntries(
      rows.map((r) => [
        `${r.agent}:${r.request_type}`,
        {
          total_requests: r.total_requests,
          completed: r.completed,
          avg_wait_sec: r.avg_wait_sec,
          max_wait_sec: r.max_wait_sec,
        },
      ]),
    );
  const allMap = byKey(allRows);
  assert.deepEqual(allMap["alpha:CONFIRMATION"], { total_requests: 1, completed: 1, avg_wait_sec: 5, max_wait_sec: 5 });
  assert.deepEqual(allMap["beta:CONFIRMATION"], { total_requests: 1, completed: 0, avg_wait_sec: null, max_wait_sec: null });
  assert.deepEqual(allMap["alpha:INPUT"], { total_requests: 1, completed: 1, avg_wait_sec: 4, max_wait_sec: 4 });
  assert.deepEqual(allMap["beta:INPUT"], { total_requests: 1, completed: 1, avg_wait_sec: 6, max_wait_sec: 6 });

  for (const agent of ["alpha", "beta"]) {
    const filteredRows = runHitlSqlAgainstRows(sharedInvocationEvents, { agent });
    const filteredMap = byKey(filteredRows);
    for (const [k, expected] of Object.entries(allMap)) {
      if (k.startsWith(`${agent}:`)) {
        assert.deepEqual(filteredMap[k], expected, `${k} must not change when filtered to agent=${agent}`);
      } else {
        assert.equal(filteredMap[k], undefined, `other agent ${k} must be excluded when filtered to ${agent}`);
      }
    }
    // Window totals for the filtered view must reflect only that agent's groups.
    const expectedReqs = filteredRows.reduce((a, r) => a + r.total_requests, 0);
    const expectedDone = filteredRows.reduce((a, r) => a + r.completed, 0);
    assert.equal(filteredRows[0]._window_total_requests, expectedReqs);
    assert.equal(filteredRows[0]._window_total_completed, expectedDone);
    assert.equal(filteredRows[0]._window_total_groups, filteredRows.length);
  }
});

test("tool failure-rate ranking uses unrounded ratio so ties at 2 decimals never invert (#636)", () => {
  // quiet_tool: 1/3000 = 0.0333...% (rounds to 0.03%)
  // busy_tool:  3/10000 = 0.0300%   (rounds to 0.03%, more raw failures)
  // Unrounded ranking MUST choose quiet_tool over busy_tool.
  const fallback = extractToolStats([
    {
      tool_name: "busy_tool",
      tool_origin: "builtin",
      total_calls: 10000,
      failures: 3,
      fail_rate_pct: 0.03,
      avg_latency_ms: 50,
      p95_latency_ms: 100,
    },
    {
      tool_name: "quiet_tool",
      tool_origin: "builtin",
      total_calls: 3000,
      failures: 1,
      fail_rate_pct: 0.03,
      avg_latency_ms: 40,
      p95_latency_ms: 90,
    },
  ]);
  assert.equal(fallback.totals.worst_tool, "quiet_tool");
  assert.equal(fallback.totals.worst_tool_calls, 3000);
  assert.equal(fallback.totals.worst_fail_rate_pct, 0.03);

  // Also verify the SQL window ranking directly in SQLite against the actual tools query logic.
  const db = new DatabaseSync(":memory:");
  try {
    db.exec(`
      CREATE TABLE grouped (
        tool_name TEXT,
        tool_origin TEXT,
        total_calls INTEGER,
        failures INTEGER,
        fail_rate_ratio REAL,
        fail_rate_pct REAL,
        avg_latency_ms REAL,
        p95_latency_ms REAL
      );
      INSERT INTO grouped VALUES
        ('busy_tool', 'builtin', 10000, 3, 3.0 / 10000.0, ROUND((3.0 / 10000.0) * 100, 2), 50, 100),
        ('quiet_tool', 'builtin', 3000, 1, 1.0 / 3000.0, ROUND((1.0 / 3000.0) * 100, 2), 40, 90);
    `);
    const toolsSql = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false }).tools;
    const outerSelect = toolsSql.slice(toolsSql.lastIndexOf("\n    SELECT\n"));
    const rows = db.prepare(outerSelect).all();
    assert.equal(rows[0].tool_name, "busy_tool");
    assert.equal(rows[0]._window_worst_tool, "quiet_tool");
    assert.equal(rows[0]._window_worst_tool_origin, "builtin");
    assert.equal(rows[0]._window_worst_tool_calls, 3000);
    assert.equal(rows[0]._window_worst_fail_rate_pct, 0.03);
  } finally {
    db.close();
  }
});

test("tool window totals disambiguate identical tool names across origins (#636)", () => {
  // Same tool_name ("search") across builtin vs mcp origins:
  // builtin is high-volume/fast/healthy; mcp is quiet/slow/failing.
  const fallback = extractToolStats([
    {
      tool_name: "search",
      tool_origin: "builtin",
      total_calls: 500,
      failures: 0,
      fail_rate_pct: 0,
      avg_latency_ms: 40,
      p95_latency_ms: 80,
    },
    {
      tool_name: "search",
      tool_origin: "mcp",
      total_calls: 5,
      failures: 4,
      fail_rate_pct: 80,
      avg_latency_ms: 1200,
      p95_latency_ms: 3500,
    },
  ]);
  assert.equal(fallback.totals.slowest_tool, "search");
  assert.equal(fallback.totals.slowest_tool_origin, "mcp");
  assert.equal(fallback.totals.worst_tool, "search");
  assert.equal(fallback.totals.worst_tool_origin, "mcp");

  const db = new DatabaseSync(":memory:");
  try {
    db.exec(`
      CREATE TABLE grouped (
        tool_name TEXT,
        tool_origin TEXT,
        total_calls INTEGER,
        failures INTEGER,
        fail_rate_ratio REAL,
        fail_rate_pct REAL,
        avg_latency_ms REAL,
        p95_latency_ms REAL
      );
      INSERT INTO grouped VALUES
        ('search', 'builtin', 500, 0, 0.0, 0.0, 40, 80),
        ('search', 'mcp', 5, 4, 0.8, 80.0, 1200, 3500);
    `);
    const toolsSql = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false }).tools;
    const outerSelect = toolsSql.slice(toolsSql.lastIndexOf("\n    SELECT\n"));
    const rows = db.prepare(outerSelect).all();
    const extracted = extractToolStats(rows);
    assert.equal(extracted.totals.slowest_tool, "search");
    assert.equal(extracted.totals.slowest_tool_origin, "mcp");
    assert.equal(extracted.totals.worst_tool, "search");
    assert.equal(extracted.totals.worst_tool_origin, "mcp");
    assert.ok(!Object.keys(extracted.rows[0]).some((k) => k.startsWith("_window_")));
  } finally {
    db.close();
  }
});

test("JS fallback tool tiebreaks match SQL UTF-8 code-point order on mixed-case and underscore ties (#636)", () => {
  // Under ICU/en-US localeCompare(), "search" sorts before "Search"; BigQuery
  // UTF-8 ORDER BY (and SQLite BINARY) orders ASCII code points: 'S' (83) < '_' (95) < 's' (115).
  const tiedNames = [
    { tool_name: "search", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "_search", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "Search", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
  ];
  const fallbackNames = extractToolStats(tiedNames);

  const tiedOrigins = [
    { tool_name: "fetch", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "fetch", tool_origin: "_mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "fetch", tool_origin: "MCP", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
  ];
  const fallbackOrigins = extractToolStats(tiedOrigins);

  const toolsSql = buildAllSections({ table: "`p.d.t`", granularity: "day", agentFilter: false }).tools;
  const outerSelect = toolsSql.slice(toolsSql.lastIndexOf("\n    SELECT\n"));
  const runSql = (rows) => {
    const db = new DatabaseSync(":memory:");
    try {
      db.exec(`
        CREATE TABLE grouped (
          tool_name TEXT, tool_origin TEXT, total_calls INTEGER, failures INTEGER,
          fail_rate_ratio REAL, fail_rate_pct REAL, avg_latency_ms REAL, p95_latency_ms REAL
        );
      `);
      const ins = db.prepare("INSERT INTO grouped VALUES (?, ?, ?, ?, ?, ?, ?, ?)");
      for (const r of rows) {
        ins.run(r.tool_name, r.tool_origin, r.total_calls, r.failures, r.failures / r.total_calls, r.fail_rate_pct, r.avg_latency_ms, r.p95_latency_ms);
      }
      return extractToolStats(db.prepare(outerSelect).all()).totals;
    } finally {
      db.close();
    }
  };

  const sqlNames = runSql(tiedNames);
  assert.equal(fallbackNames.totals.slowest_tool, "Search");
  assert.equal(fallbackNames.totals.worst_tool, "Search");
  assert.equal(fallbackNames.totals.slowest_tool, sqlNames.slowest_tool);
  assert.equal(fallbackNames.totals.worst_tool, sqlNames.worst_tool);

  const sqlOrigins = runSql(tiedOrigins);
  assert.equal(fallbackOrigins.totals.slowest_tool_origin, "MCP");
  assert.equal(fallbackOrigins.totals.worst_tool_origin, "MCP");
  assert.equal(fallbackOrigins.totals.slowest_tool_origin, sqlOrigins.slowest_tool_origin);
  assert.equal(fallbackOrigins.totals.worst_tool_origin, sqlOrigins.worst_tool_origin);

  // Non-BMP vs high-BMP tie: UTF-16 `<` puts "\u{1F600}x" (0xD83D) before "\uFF5Ex" (0xFF5E),
  // whereas UTF-8 code-point order (BigQuery & SQLite BINARY) puts "\uFF5Ex" (U+FF5E) first.
  const tiedUnicode = [
    { tool_name: "\u{1F600}x", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "\uFF5Ex", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
  ];
  const fallbackUnicode = extractToolStats(tiedUnicode);
  const sqlUnicode = runSql(tiedUnicode);
  assert.equal(fallbackUnicode.totals.slowest_tool, "\uFF5Ex");
  assert.equal(fallbackUnicode.totals.worst_tool, "\uFF5Ex");
  assert.equal(fallbackUnicode.totals.slowest_tool, sqlUnicode.slowest_tool);
  assert.equal(fallbackUnicode.totals.worst_tool, sqlUnicode.worst_tool);

  // Prefix tie: shorter prefix "search" must sort before "search_docs".
  const tiedPrefix = [
    { tool_name: "search_docs", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
    { tool_name: "search", tool_origin: "mcp", total_calls: 10, failures: 2, fail_rate_pct: 20, avg_latency_ms: 100, p95_latency_ms: 250 },
  ];
  const fallbackPrefix = extractToolStats(tiedPrefix);
  const sqlPrefix = runSql(tiedPrefix);
  assert.equal(fallbackPrefix.totals.slowest_tool, "search");
  assert.equal(fallbackPrefix.totals.worst_tool, "search");
  assert.equal(fallbackPrefix.totals.slowest_tool, sqlPrefix.slowest_tool);
  assert.equal(fallbackPrefix.totals.worst_tool, sqlPrefix.worst_tool);

  // NULL vs '' tool_origin tie must be deterministic ('' before NULL) regardless of input order.
  for (const order of [
    [null, ""],
    ["", null],
  ]) {
    const tiedNullOrigin = order.map((tool_origin) => ({
      tool_name: "search",
      tool_origin,
      total_calls: 10,
      failures: 2,
      fail_rate_pct: 20,
      avg_latency_ms: 100,
      p95_latency_ms: 250,
    }));
    const fbNull = extractToolStats(tiedNullOrigin);
    const sqlNull = runSql(tiedNullOrigin);
    assert.equal(fbNull.totals.slowest_tool_origin, "");
    assert.equal(fbNull.totals.worst_tool_origin, "");
    assert.equal(sqlNull.slowest_tool_origin, "");
    assert.equal(sqlNull.worst_tool_origin, "");
    assert.equal([...tiedNullOrigin].sort(compareSlowestTool)[0].tool_origin, "");
  }

  // Shared compareSlowestTool used by legacy renderTools fallback matches SQL/extractToolStats tiebreaks.
  assert.equal([...tiedNames].sort(compareSlowestTool)[0].tool_name, "Search");
  assert.equal([...tiedOrigins].sort(compareSlowestTool)[0].tool_origin, "MCP");
  assert.equal([...tiedUnicode].sort(compareSlowestTool)[0].tool_name, "\uFF5Ex");
  assert.equal([...tiedPrefix].sort(compareSlowestTool)[0].tool_name, "search");
});

test("HITL SQL handles NULL-agent requests, same-timestamp pairs, and cross-invocation isolation (#636)", () => {
  const ts = (sec) => new Date(Date.parse("2026-08-06T00:00:00Z") + sec * 1000).toISOString();

  const events = [
    // 1. NULL-agent request paired with completion in inv-null
    { session_id: "s1", invocation_id: "inv-null", agent: null, event_type: "HITL_CONFIRMATION_REQUEST", timestamp: ts(10) },
    { session_id: "s1", invocation_id: "inv-null", agent: null, event_type: "HITL_CONFIRMATION_COMPLETED", timestamp: ts(18) },
    // 2. Same-timestamp request and completion in inv-same -> wait 0s (request sorts before completion)
    { session_id: "s1", invocation_id: "inv-same", agent: "alpha", event_type: "HITL_INPUT_COMPLETED", timestamp: ts(20) },
    { session_id: "s1", invocation_id: "inv-same", agent: "alpha", event_type: "HITL_INPUT_REQUEST", timestamp: ts(20) },
    // 3. Cross-invocation isolation in the same session: inv-A unanswered, inv-B answered
    { session_id: "s1", invocation_id: "inv-A", agent: "beta", event_type: "HITL_CREDENTIAL_REQUEST", timestamp: ts(30) },
    { session_id: "s1", invocation_id: "inv-B", agent: "gamma", event_type: "HITL_CREDENTIAL_REQUEST", timestamp: ts(35) },
    { session_id: "s1", invocation_id: "inv-B", agent: "gamma", event_type: "HITL_CREDENTIAL_COMPLETED", timestamp: ts(37) },
  ];

  const all = runHitlSqlAgainstRows(events);
  const byKey = Object.fromEntries(all.map((r) => [`${r.agent ?? "NULL"}:${r.request_type}`, r]));
  assert.equal(byKey["NULL:CONFIRMATION"].total_requests, 1);
  assert.equal(byKey["NULL:CONFIRMATION"].completed, 1);
  assert.equal(byKey["NULL:CONFIRMATION"].avg_wait_sec, 8);
  assert.equal(byKey["alpha:INPUT"].total_requests, 1);
  assert.equal(byKey["alpha:INPUT"].completed, 1);
  assert.equal(byKey["alpha:INPUT"].avg_wait_sec, 0);
  assert.equal(byKey["beta:CREDENTIAL"].total_requests, 1);
  assert.equal(byKey["beta:CREDENTIAL"].completed, 0, "inv-B completion must never leak into inv-A");
  assert.equal(byKey["gamma:CREDENTIAL"].total_requests, 1);
  assert.equal(byKey["gamma:CREDENTIAL"].completed, 1);
  assert.equal(byKey["gamma:CREDENTIAL"].avg_wait_sec, 2);

  // Filtering to a named agent excludes NULL-agent requests without altering alpha's wait.
  const alphaOnly = runHitlSqlAgainstRows(events, { agent: "alpha" });
  assert.equal(alphaOnly.length, 1);
  assert.equal(alphaOnly[0].agent, "alpha");
  assert.equal(alphaOnly[0].completed, 1);
  assert.equal(alphaOnly[0].avg_wait_sec, 0);
});
