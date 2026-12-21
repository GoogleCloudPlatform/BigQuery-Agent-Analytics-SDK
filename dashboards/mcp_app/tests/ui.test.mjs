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

// UI primitive unit tests and minimal DOM smoke tests (#636).
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { withScope } from "../src/ca.js";
import { mockDashboard } from "../src/mock.js";
import {
  applyAuthoritativeDashboardData,
  applyStandaloneDashboardFailure,
  applyStandaloneDashboardSuccess,
  applyStandaloneLoginSuccess,
  authFailureNote,
  bucketLabel,
  canOpenLoginPromptForEpoch,
  chartCard,
  classifyStandaloneAuthFailure,
  dataTable,
  delegationSubtitle,
  deltaChip,
  emptyNote,
  extractTraceListRows,
  fmtCompact,
  fmtInt,
  fmtMs,
  fmtPct,
  fmtUSD,
  hBars,
  isAuthThrottleMessage,
  lineChart,
  niceMax,
  renderAskExchangeCard,
  resolveHashAgentUpdate,
  shouldDeferStandaloneTracesFetch,
  sparkline,
  stackedColumns,
  table,
  tile,
  tileRow,
  toCSV,
  toolResultError,
  validateTraceListRows,
} from "../src/ui.js";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");

// ---- minimal DOM shim for headless smoke tests (zero external deps)

class FakeClassList {
  #set = new Set();
  add(...names) {
    for (const n of names) if (n) this.#set.add(n);
  }
  remove(...names) {
    for (const n of names) this.#set.delete(n);
  }
  contains(n) {
    return this.#set.has(n);
  }
  toString() {
    return [...this.#set].join(" ");
  }
}

class FakeNode {
  constructor(tag, text = "") {
    this.tagName = tag;
    this.children = [];
    this.attributes = new Map();
    this.style = {};
    this.classList = new FakeClassList();
    this.listeners = new Map();
    this.clientWidth = 560;
    this.hidden = false;
    this._text = text;
  }
  get className() {
    return this.classList.toString();
  }
  set className(v) {
    this.classList = new FakeClassList();
    for (const part of String(v ?? "").split(/\s+/)) if (part) this.classList.add(part);
  }
  get textContent() {
    if (!this.children.length) return this._text;
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  replaceChildren(...nodes) {
    this.children = [...nodes];
    this._text = "";
  }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
  }
  getAttribute(k) {
    return this.attributes.get(k) ?? null;
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) ?? [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  getBoundingClientRect() {
    return { left: 0, top: 0, width: 560, height: 220, bottom: 220, right: 560 };
  }
}

function walk(node, out = []) {
  out.push(node);
  for (const c of node.children ?? []) walk(c, out);
  return out;
}

function withFakeDom(fn) {
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const tooltip = new FakeNode("div");
  tooltip.setAttribute("id", "tooltip");
  globalThis.document = {
    createElement: (tag) => new FakeNode(tag.toLowerCase()),
    createElementNS: (_ns, tag) => new FakeNode(tag.toLowerCase()),
    createTextNode: (text) => new FakeNode("#text", String(text)),
    getElementById: (id) => (id === "tooltip" ? tooltip : null),
  };
  globalThis.window = { innerWidth: 1024, innerHeight: 768 };
  try {
    return fn();
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
}

// ---- pure formatter & UTC tests

test("bucketLabel uses UTC regardless of viewer timezone (#636)", () => {
  assert.equal(bucketLabel("2026-11-30T00:00:00Z", "day"), "Nov 30 UTC");
  assert.equal(bucketLabel("2026-11-30T01:00:00Z", "hour"), "Nov 30, 01:00 UTC");
  assert.equal(bucketLabel("2026-11-30T23:00:00Z", "hour"), "Nov 30, 23:00 UTC");
  assert.equal(bucketLabel("not-a-date", "day"), "not-a-date");

  // Prove timezone invariance across a negative offset (America/Los_Angeles)
  // and a half-hour offset (Asia/Kolkata, +05:30).
  const script =
    'import { bucketLabel } from "./src/ui.ts";' +
    'console.log(JSON.stringify([bucketLabel("2026-11-30T00:00:00Z","day"),bucketLabel("2026-11-30T01:00:00Z","hour")]));';
  for (const tz of ["UTC", "America/Los_Angeles", "Asia/Kolkata"]) {
    const out = execFileSync(process.execPath, ["--import", "tsx", "--input-type=module", "-e", script], {
      cwd: root,
      env: { ...process.env, TZ: tz },
      encoding: "utf-8",
    }).trim();
    assert.deepEqual(JSON.parse(out), ["Nov 30 UTC", "Nov 30, 01:00 UTC"], `TZ=${tz} must keep UTC bucket labels`);
  }
});

test("toCSV neutralizes spreadsheet formulas and escapes RFC 4180 characters", () => {
  const csv = toCSV(
    ["Name", "Value"],
    [
      ["=SUM(A1:A2)", "10"],
      ["+cmd", "a,b"],
      ["-1", 'say "hi"'],
      ["@evil", "line1\nline2"],
      ["safe", "42"],
    ],
  );
  const lines = csv.split("\n");
  assert.equal(lines[0], "Name,Value");
  assert.equal(lines[1], "'=SUM(A1:A2),10");
  assert.equal(lines[2], `'+cmd,"a,b"`);
  assert.equal(lines[3], `'-1,"say ""hi"""`);
  assert.ok(csv.includes(`'@evil,"line1\nline2"`));
  assert.ok(csv.endsWith("\nsafe,42"));
});

test("numeric formatters and niceMax handle boundaries cleanly", () => {
  assert.equal(fmtInt(null), "—");
  assert.equal(fmtInt(1234.6), "1,235");
  assert.equal(fmtCompact(1_500_000), "1.5M");
  assert.equal(fmtCompact(25_000), "25.0K");
  assert.equal(fmtMs(850), "850 ms");
  assert.equal(fmtMs(2500), "2.5 s");
  assert.equal(fmtMs(120_000), "2.0 min");
  assert.equal(fmtPct(12.5), "12.5%");
  assert.equal(fmtUSD(0.0042), "$0.0042");
  assert.equal(fmtUSD(12.345), "$12.35");
  assert.equal(fmtUSD(2500), "$2.5K");
  assert.equal(niceMax(0), 1);
  assert.equal(niceMax(23), 25);
  assert.equal(niceMax(73), 100);
});

// ---- Traces tab MCP error handling (#636)

test("extractTraceListRows surfaces MCP isError and malformed results instead of [] (#636)", () => {
  assert.equal(toolResultError({ isError: false, content: [] }), null);
  assert.equal(
    toolResultError({ isError: true, content: [{ type: "text", text: "Server busy: too many concurrent BigQuery jobs" }] }),
    "Server busy: too many concurrent BigQuery jobs",
  );
  assert.throws(
    () =>
      extractTraceListRows({
        isError: true,
        content: [{ type: "text", text: "Quota exceeded" }],
        structuredContent: { data: [] },
      }),
    /Quota exceeded/,
    "an isError tool result must never fall through to an empty trace list",
  );
  assert.throws(
    () => extractTraceListRows({ isError: true, content: [] }),
    /Tool call failed/,
  );
  assert.throws(
    () => extractTraceListRows({ structuredContent: {} }),
    /no trace list/,
    "a missing data array must throw instead of defaulting to []",
  );
  // Partial rows missing trace_id/start_ts strings or finite numeric metrics
  // must fail validation before renderTraces renders `NaN min` or crashes.
  const validBase = {
    trace_id: "t1",
    start_ts: "2026-08-06T00:00:00Z",
    last_ts: "2026-08-06T00:00:01Z",
    duration_ms: 1000,
    events: 2,
    error_events: 1,
    agents: "coder",
  };
  for (const badRow of [
    null,
    { ...validBase, trace_id: null },
    { ...validBase, start_ts: null },
    { trace_id: "t1" },
    { ...validBase, trace_id: 123 },
    { ...validBase, duration_ms: "bad" },
    { ...validBase, duration_ms: Number.NaN },
    { ...validBase, duration_ms: Number.POSITIVE_INFINITY },
    { ...validBase, duration_ms: undefined },
    { ...validBase, events: "2" },
    { ...validBase, events: Number.NaN },
    { ...validBase, error_events: null },
    { ...validBase, error_events: Number.NaN },
    { ...validBase, agents: 42 },
  ]) {
    assert.throws(
      () => extractTraceListRows({ structuredContent: { data: [badRow] } }),
      /malformed trace row/,
      `partial trace row ${JSON.stringify(badRow)} must be rejected`,
    );
    assert.throws(() => validateTraceListRows([badRow]), /malformed trace row/);
  }
  const ok = extractTraceListRows({
    structuredContent: {
      data: [validBase, { ...validBase, trace_id: "t2", duration_ms: 0, events: 1, error_events: 0, agents: null }],
    },
  });
  assert.equal(ok.length, 2);
  assert.equal(ok[0].trace_id, "t1");
  assert.equal(ok[1].agents, null, "agents: null must remain valid on trace rows");
  assert.deepEqual(extractTraceListRows({ structuredContent: { data: [] } }), []);
});

test("authFailureNote surfaces Retry-After guidance on 429 and detects auth throttle messages (#636)", () => {
  assert.equal(isAuthThrottleMessage("Too many failed authentication attempts — retry shortly."), true);
  assert.equal(isAuthThrottleMessage("Too many failed login attempts — retry shortly."), true);
  assert.equal(isAuthThrottleMessage("BigQuery rate limit exceeded"), false);
  assert.equal(
    authFailureNote(429, "Too many failed authentication attempts — retry shortly.", "47"),
    "Too many failed authentication attempts — retry in 47s.",
  );
  assert.equal(
    authFailureNote(429, "Too many failed authentication attempts", "12"),
    "Too many failed authentication attempts — retry in 12s.",
  );
  assert.match(authFailureNote(429, null, null), /retry shortly/i);
  assert.equal(authFailureNote(401, "Invalid token", null), "Invalid token");
  assert.equal(authFailureNote(401, null, null), "Invalid token — try again.");
});

test("standalone 429 recovers on subsequent 200, keeps loaded data on shared-IP 429, and preserves pendingAgent (#636)", () => {
  const throttleMsg = "Too many failed authentication attempts — retry shortly.";

  // 1. Initial load (no loaded data) with #agent=coder hits 429 -> prompts sign-in,
  //    preserves pendingAgent, and clears authRequired once a subsequent 200 arrives.
  const state = { authRequired: false, authPromptNote: "", pendingAgent: "coder", authEpoch: 0 };
  const pushed1 = state.pendingAgent;
  state.pendingAgent = undefined;
  const o1 = applyStandaloneDashboardFailure(state, 429, throttleMsg, "30", false, pushed1, 0);
  assert.equal(o1.action, "login");
  assert.equal(o1.note, "Too many failed authentication attempts — retry in 30s.");
  assert.equal(state.authRequired, true);
  assert.equal(state.authPromptNote, o1.note);
  assert.equal(state.pendingAgent, "coder", "initial #agent must survive a 429 on first load");

  // Wait past Retry-After, then an authenticated GET /api/dashboard returns 200:
  const pushed2 = state.pendingAgent;
  state.pendingAgent = undefined;
  assert.equal(pushed2, "coder");
  applyStandaloneDashboardSuccess(state);
  assert.equal(state.authRequired, false, "200 dashboard response must clear authRequired instead of staying stuck on Sign in");
  assert.equal(state.authPromptNote, "");
  assert.equal(state.authEpoch, 1, "clearing an active auth gate advances authEpoch");

  // 2. Shared-IP 429 during refresh with already-loaded data keeps dashboard visible (banner, not login card).
  const o2 = applyStandaloneDashboardFailure(state, 429, throttleMsg, "45", true, undefined, state.authEpoch);
  assert.equal(o2.action, "banner");
  assert.equal(o2.note, "Too many failed authentication attempts — retry in 45s. Showing previously loaded data.");
  assert.equal(state.authRequired, false, "shared-IP 429 must not wipe an already-loaded dashboard");

  // 3. True 401 with loaded data still forces Sign in and preserves any pending agent push.
  const o3 = applyStandaloneDashboardFailure(state, 401, "Unauthorized", null, true, "billing", state.authEpoch);
  assert.equal(o3.action, "login");
  assert.equal(o3.note, "");
  assert.equal(state.authRequired, true);
  assert.equal(state.pendingAgent, "billing", "pending agent must survive a 401 before sign-in");

  // 4. Non-auth 500 error leaves authRequired untouched while preserving pending agent.
  applyStandaloneDashboardSuccess(state);
  state.pendingAgent = undefined;
  const o4 = applyStandaloneDashboardFailure(state, 500, "BigQuery timeout", null, false, "analyst", state.authEpoch);
  assert.equal(o4.action, "error");
  assert.equal(state.authRequired, false);
  assert.equal(state.pendingAgent, "analyst");

  // 5. /api/traces 429 classification mirrors dashboard behavior (login when no data, banner when loaded).
  assert.equal(classifyStandaloneAuthFailure(429, throttleMsg, "15", false).action, "login");
  assert.equal(classifyStandaloneAuthFailure(429, throttleMsg, "15", true).action, "banner");
});

test("authoritative dashboard push clears stale pendingAgent (specific & all-agents) while preserving newer pendingAgent (#636)", () => {
  // 1. Failed widget refresh restores a specific agent; a newer authoritative host push clears it.
  const specific = { authRequired: false, authPromptNote: "", pendingAgent: undefined, authEpoch: 0 };
  applyStandaloneDashboardFailure(specific, 500, "tool error", null, true, "old_agent");
  assert.equal(specific.pendingAgent, "old_agent");
  applyAuthoritativeDashboardData(specific);
  assert.equal(specific.pendingAgent, undefined, "authoritative dashboard push must clear stale specific pendingAgent");
  assert.equal(specific.authRequired, false);

  // 2. Failed widget refresh restores the empty all-agents sentinel (""); authoritative host push clears it too.
  const allAgents = { authRequired: false, authPromptNote: "", pendingAgent: undefined, authEpoch: 0 };
  applyStandaloneDashboardFailure(allAgents, 500, "tool error", null, true, "");
  assert.equal(allAgents.pendingAgent, "");
  applyAuthoritativeDashboardData(allAgents);
  assert.equal(allAgents.pendingAgent, undefined, "authoritative dashboard push must clear stale all-agents sentinel");

  // 3. Standalone login success clears authRequired, advances authEpoch, and preserves pendingAgent for post-login refresh().
  const loginState = { authRequired: true, authPromptNote: "Sign in", pendingAgent: "coder", authEpoch: 0 };
  applyStandaloneLoginSuccess(loginState);
  assert.equal(loginState.authRequired, false);
  assert.equal(loginState.authPromptNote, "");
  assert.equal(loginState.authEpoch, 1);
  assert.equal(loginState.pendingAgent, "coder", "standalone login must preserve #agent=... for post-login refresh");

  // 4. Delayed pre-login 401 (from authEpoch 0) must NEVER re-open Sign in after login advanced authEpoch to 1.
  assert.equal(canOpenLoginPromptForEpoch(loginState, 0), false);
  assert.equal(canOpenLoginPromptForEpoch(loginState, 1), true);
  const late401 = applyStandaloneDashboardFailure(loginState, 401, "Unauthorized", null, true, undefined, 0);
  assert.equal(late401.action, "error");
  assert.equal(loginState.authRequired, false, "late pre-login 401 must not replace signed-in view with Sign in");

  // 5. Restoring pushedAgent on an older failure must never overwrite a newer pendingAgent (including "").
  const newerSpecific = { authRequired: false, authPromptNote: "", pendingAgent: "newer_agent", authEpoch: 0 };
  applyStandaloneDashboardFailure(newerSpecific, 500, "stale error", null, true, "old_agent");
  assert.equal(newerSpecific.pendingAgent, "newer_agent");
  const newerAll = { authRequired: false, authPromptNote: "", pendingAgent: "", authEpoch: 0 };
  applyStandaloneDashboardFailure(newerAll, 500, "stale error", null, true, "old_agent");
  assert.equal(newerAll.pendingAgent, "");
});

test("initial standalone traces fetch defers until default range is known and hash navigation clears pendingAgent (#636)", () => {
  // Standalone HTTP #view=traces with no explicit range and no loaded dashboard must defer /api/traces
  // until /api/dashboard supplies the server's configured BQAA_DEFAULT_HOURS.
  assert.equal(
    shouldDeferStandaloneTracesFetch({ embedded: false, isHttp: true, hasLoadedData: false, rangeTouched: false }),
    true,
  );
  assert.equal(
    shouldDeferStandaloneTracesFetch({ embedded: false, isHttp: true, hasLoadedData: true, rangeTouched: false }),
    false,
  );
  assert.equal(
    shouldDeferStandaloneTracesFetch({ embedded: false, isHttp: true, hasLoadedData: false, rangeTouched: true }),
    false,
  );
  assert.equal(
    shouldDeferStandaloneTracesFetch({ embedded: false, isHttp: false, hasLoadedData: false, rangeTouched: false }),
    false,
  );
  assert.equal(
    shouldDeferStandaloneTracesFetch({ embedded: true, isHttp: true, hasLoadedData: false, rangeTouched: false }),
    false,
  );

  // Hash navigation while Sign-in is open: moving from #agent=coder to a fragment without agent clears pendingAgent.
  assert.deepEqual(resolveHashAgentUpdate("", "coder", [""]), {
    changed: true,
    selectValue: "",
    clearPending: true,
  });
  // Moving to a different not-yet-loaded agent updates pendingAgent.
  assert.deepEqual(resolveHashAgentUpdate("analyst", "coder", [""]), {
    changed: true,
    pendingAgent: "analyst",
    clearPending: false,
  });
  // Same active agent is a no-op.
  assert.deepEqual(resolveHashAgentUpdate("coder", "coder", [""]), {
    changed: false,
    clearPending: false,
  });
});

test("classifyStandaloneAuthFailure honors known non-401 HTTP statuses and word boundaries (#636)", () => {
  // Known non-401 HTTP statuses must NEVER trigger the Sign-in prompt even if detail mentions "unauthorized" or "401".
  for (const [status, detail] of [
    [500, "Google ADC error: unauthorized_client"],
    [500, "Query exceeded limit: 1401946112 bytes billed"],
    [403, "Access Denied: unauthorized on dataset"],
    [502, "Upstream 401 gateway error"],
    [429, "Rate limit exceeded (job 40123)"],
  ]) {
    const out = classifyStandaloneAuthFailure(status, detail, "30", true);
    assert.equal(out.action, "error", `HTTP ${status} (${detail}) must stay error, not ${out.action}`);
  }
  assert.equal(classifyStandaloneAuthFailure(401, "Invalid token", null, true).action, "login");
  // When HTTP status is unavailable (status === null), word-bounded 401/unauthorized still triggers login,
  // while bare substrings inside larger numbers (e.g. byte counts) stay errors.
  assert.equal(classifyStandaloneAuthFailure(null, "HTTP 401 Unauthorized", null, false).action, "login");
  assert.equal(classifyStandaloneAuthFailure(null, "Query scanned 1401946112 bytes", null, true).action, "error");
});

test("mcp-app.ts wires post-login DOM teardown, in-flight reset, trace deferral, hash scope, and auth handlers (#636)", () => {
  const src = readFileSync(path.join(root, "src", "mcp-app.ts"), "utf-8");
  assert.match(
    src,
    /if \(res\.ok\) \{\s*applyStandaloneLoginSuccess\(authState\);\s*resetStandaloneInflightAfterLogin\(\);\s*loginDraft = "";\s*input\.value = "";\s*renderView\(\);\s*void refresh\(\);/,
    "successful login must advance authEpoch, reset in-flight secondary fetches, clear input.value, and re-render view before post-login refresh()",
  );
  assert.match(
    src,
    /if \(!deferInitialTracesFetch\(\)\) void fetchTracesList\(\);/,
    "renderTraces must defer initial standalone HTTP trace fetch until effective range is known",
  );
  assert.match(
    src,
    /if \(!force && deferInitialTracesFetch\(\)\) return;/,
    "fetchTracesList must defer until effective range is known",
  );
  assert.match(
    src,
    /resolveHashAgentUpdate\(\s*state\.agent \?\? "",\s*currentAgent\(\),/,
    "hashchange must compare against currentAgent() including pendingAgent",
  );
  assert.match(
    src,
    /function setData\(d: DashboardData\): void \{\s*applyAuthoritativeDashboardData\(authState\);/,
    "setData must clear both authRequired and any superseded pendingAgent",
  );
  assert.match(
    src,
    /const wasGated = authState\.authRequired;\s*applyStandaloneDashboardSuccess\(authState\);[\s\S]{0,120}if \(wasGated && !embedded && data == null\) void refresh\(\);/,
    "traces 200 clearing an initial auth gate with data == null must trigger dashboard refresh()",
  );
  assert.match(
    src,
    /\.filter\(\(r\) => r\.p95_latency_ms != null\)\.sort\(compareSlowestTool\)\[0\]/,
    "legacy renderTools fallback must use compareSlowestTool",
  );
  const secondaryMatches = src.match(/handleStandaloneSecondaryAuthError\(/g) ?? [];
  assert.ok(
    secondaryMatches.length >= 5,
    "widget (estimate + run), ask, traces list, and single trace must all route through handleStandaloneSecondaryAuthError",
  );
});

test("strict Ask rejection omits result-bearing step titles in both serialized payload and rendered card (#636)", () => {
  const scope = { startIso: "2026-08-06T00:00:00Z", endIso: "2026-08-07T00:00:00Z", agent: "billing" };
  const unscoped = {
    question: "How many rows?",
    answer: "Found 999999 rows in other_agent.",
    steps: ["Counted 999999 rows in other_agent", "Aggregated out-of-scope totals"],
    sql: "SELECT COUNT(*) AS n FROM `proj.data.agent_events`",
    schema: ["n"],
    rows: [{ n: 999999 }],
    followups: ["Show other_agent breakdown"],
    queries: [{ sql: "SELECT COUNT(*) AS n FROM `proj.data.agent_events`", row_count: 1, data_bearing: true }],
  };
  const blocked = withScope(unscoped, scope, "proj.data.agent_events", { enforce: true });
  const serialized = JSON.stringify(blocked);
  assert.ok(!serialized.includes("999999"));
  assert.ok(!serialized.includes("other_agent"));
  assert.deepEqual(blocked.steps, []);
  assert.equal(blocked.sql, null);
  assert.deepEqual(blocked.queries, []);

  withFakeDom(() => {
    const blockedCard = renderAskExchangeCard(blocked, () => {});
    assert.match(blockedCard.textContent, /Scope not verified/);
    assert.match(blockedCard.textContent, /Scope enforcement blocked/);
    assert.ok(!blockedCard.textContent.includes("999999"), "rendered blocked Ask card must not leak step counts");
    assert.ok(!blockedCard.textContent.includes("other_agent"), "rendered blocked Ask card must not leak step titles");
    assert.ok(!walk(blockedCard).some((n) => n.classList.contains("sub")), "rendered blocked Ask card must not mount a step-summary bar");
    assert.ok(!blockedCard.textContent.includes("Generated SQL"), "rendered blocked Ask card must not render SQL");

    // Verified exchange still renders steps, SQL disclosure, rows, and followups
    const scopedSql = `SELECT COUNT(*) AS n FROM \`proj.data.agent_events\` WHERE timestamp BETWEEN '${scope.startIso}' AND '${scope.endIso}' AND agent = 'billing'`;
    const verified = withScope(
      { ...unscoped, sql: scopedSql, queries: [{ sql: scopedSql, row_count: 1, data_bearing: true }] },
      scope,
      "proj.data.agent_events",
      { enforce: true },
    );
    const okCard = renderAskExchangeCard(verified, () => {});
    assert.match(okCard.textContent, /2 analysis steps/);
    assert.match(okCard.textContent, /Generated SQL/);
    assert.match(okCard.textContent, /Show other_agent breakdown/);
  });
});

// ---- DOM smoke tests (#636)

test("DOM smoke test renders mock dashboard charts, tiles, tables, and safe textContent (#636)", () => {
  withFakeDom(() => {
    const start = new Date("2026-11-25T00:00:00Z");
    const end = new Date("2026-11-30T00:00:00Z");
    const d = mockDashboard(start, end, "day");

    // Line chart renders SVG with UTC tick labels
    const lineWrap = document.createElement("div");
    lineChart(
      lineWrap,
      d.timeseries,
      [{ name: "Events", cssVar: "--s1", values: d.timeseries.map((b) => b.events) }],
      { yFmt: fmtInt, granularity: "day", ariaLabel: "Events over time", areaFirst: true },
    );
    const lineNodes = walk(lineWrap);
    const svg = lineNodes.find((n) => n.tagName === "svg");
    assert.ok(svg, "lineChart must mount an SVG");
    assert.equal(svg.getAttribute("role"), "img");
    assert.ok(lineNodes.some((n) => n.tagName === "path"), "lineChart must draw series path");
    assert.ok(
      lineNodes.some((n) => n.tagName === "text" && /UTC/.test(n.textContent)),
      "x-axis ticks must display UTC labels",
    );

    // Stacked columns
    const colWrap = document.createElement("div");
    stackedColumns(
      colWrap,
      d.timeseries,
      [
        { name: "Prompt", cssVar: "--s1", values: d.timeseries.map((b) => b.prompt_tokens) },
        { name: "Completion", cssVar: "--s2", values: d.timeseries.map((b) => b.completion_tokens) },
      ],
      { yFmt: fmtCompact, granularity: "day", ariaLabel: "Tokens over time" },
    );
    assert.ok(walk(colWrap).some((n) => n.tagName === "svg"), "stackedColumns must mount an SVG");

    // Empty chart with sectionError displays Query failed
    const errWrap = document.createElement("div");
    lineChart(errWrap, [], [], { yFmt: fmtInt, granularity: "day", ariaLabel: "Empty", sectionError: "deadline exceeded" });
    assert.match(errWrap.textContent, /Query failed: deadline exceeded/);

    // Horizontal bars & table keep HTML payloads as inert textContent
    const hostile = "<img src=x onerror=alert(1)>";
    const barWrap = document.createElement("div");
    hBars(barWrap, [{ label: hostile, segs: [{ cssVar: "--s1", value: 10 }], display: "10", tooltipTitle: hostile, tooltipRows: [] }]);
    const barNodes = walk(barWrap);
    assert.ok(!barNodes.some((n) => n.tagName === "img"), "HTML payloads must never be parsed into DOM nodes");
    assert.ok(barWrap.textContent.includes(hostile));

    const tblWrap = document.createElement("div");
    table(tblWrap, [{ label: "Tool", get: (r) => r.name }], [{ name: hostile }]);
    assert.ok(!walk(tblWrap).some((n) => n.tagName === "img"));
    assert.ok(tblWrap.textContent.includes(hostile));

    // Tiles, sparklines, delta chips, chart cards, accessible data tables
    const row = tileRow(
      tile("Events", fmtCompact(d.overview.total_events), "detail", d.timeseries.map((b) => b.events), {
        cur: 120,
        prev: 100,
        upIs: "bad",
      }),
    );
    assert.ok(walk(row).some((n) => n.tagName === "svg"), "tile sparkline mounts SVG");
    assert.match(row.textContent, /▲ 20%/);

    const chip = deltaChip({ cur: 80, prev: 100, upIs: "bad" });
    assert.ok(chip?.classList.contains("good"));
    assert.equal(sparkline([1]), null);

    const card = chartCard("Card", "sub", [{ name: "A", cssVar: "--s1", kind: "line" }, { name: "B", cssVar: "--s2", kind: "line" }]);
    card.card.appendChild(dataTable({ head: ["K", "V"], rows: [["x", "1"]] }, "test:key", "Show data (top 30 of 45 pairs)"));
    assert.ok(walk(card.card).some((n) => n.tagName === "details"));
    assert.match(card.card.textContent, /Show data \(top 30 of 45 pairs\)/);

    const empty = document.createElement("div");
    emptyNote(empty);
    assert.match(empty.textContent, /No data in this window/);
  });
});

test("delegationSubtitle labels chart bar cap and table/CSV cap separately (#636)", () => {
  assert.equal(delegationSubtitle(5, 5), "parent → child span relationships");
  assert.equal(
    delegationSubtitle(20, 20),
    "parent → child span relationships (chart shows top 12 of 20 pairs; table & CSV include all 20)",
  );
  assert.equal(
    delegationSubtitle(30, 45),
    "parent → child span relationships (chart shows top 12; table & CSV show top 30 of 45 pairs)",
  );
  assert.equal(
    delegationSubtitle(10, 45),
    "parent → child span relationships (showing top 10 of 45 pairs)",
  );
});
