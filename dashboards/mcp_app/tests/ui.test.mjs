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
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { buildSync as esbuildSync } from "esbuild";
import { withScope } from "../src/ca.js";
import { mockDashboard } from "../src/mock.js";
import {
  activeAuthThrottleNote,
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
  recordAuthThrottle,
  renderAskExchangeCard,
  resolveAuthPromptNote,
  resolveHashAgentUpdate,
  resolveStandaloneTimeRange,
  setAgentSelectOptions,
  sparkline,
  stackedColumns,
  table,
  tile,
  tileRow,
  timeRangeArgument,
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
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.title = "";
    this.type = "";
    this.placeholder = "";
    this.dataset = {};
    this.parentElement = null;
    this._text = text;
  }
  get id() {
    return this.attributes.get("id") ?? "";
  }
  set id(v) {
    this.attributes.set("id", String(v));
  }
  get options() {
    return this.children.filter((c) => c.tagName === "option");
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
  get firstChild() {
    return this.children[0] ?? null;
  }
  appendChild(child) {
    if (child.parentElement) child.remove();
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  insertBefore(child, ref) {
    if (child === ref) return child;
    if (child.parentElement) child.remove();
    child.parentElement = this;
    if (!ref) {
      this.children.push(child);
      return child;
    }
    const idx = this.children.indexOf(ref);
    if (idx < 0) this.children.push(child);
    else this.children.splice(idx, 0, child);
    return child;
  }
  replaceChildren(...nodes) {
    for (const n of nodes) n.parentElement = this;
    this.children = [...nodes];
    this._text = "";
  }
  remove() {
    if (this.parentElement) {
      const parent = this.parentElement;
      parent.children = parent.children.filter((c) => c !== this);
      if (parent.tagName === "select" && parent.value === this.value) {
        parent.value = parent.options[0]?.value ?? "";
      }
      this.parentElement = null;
    }
  }
  replaceWith(...nodes) {
    if (!this.parentElement) return;
    const p = this.parentElement;
    const idx = p.children.indexOf(this);
    if (idx < 0) return;
    for (const n of nodes) n.parentElement = p;
    p.children.splice(idx, 1, ...nodes);
    this.parentElement = null;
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
  dispatchEvent(ev) {
    const type = typeof ev === "string" ? ev : ev.type;
    for (const fn of this.listeners.get(type) ?? []) fn(ev);
  }
  click() {
    this.dispatchEvent({ type: "click" });
  }
  focus() {}
  scrollIntoView() {}
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel.startsWith("#") && cur.id === sel.slice(1)) return cur;
      if (sel.startsWith(".") && cur.classList.contains(sel.slice(1))) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] ?? null;
  }
  querySelectorAll(sel) {
    const nodes = walk(this).slice(1);
    if (sel.startsWith("#")) return nodes.filter((n) => n.id === sel.slice(1));
    if (sel.startsWith(".")) return nodes.filter((n) => n.classList.contains(sel.slice(1)));
    const attrM = sel.match(/^([a-z]+)?\[([a-z0-9-]+)="([^"]*)"\]$/i);
    if (attrM) {
      const [, tag, attr, val] = attrM;
      return nodes.filter((n) => (!tag || n.tagName === tag.toLowerCase()) && n.getAttribute(attr) === val);
    }
    return nodes.filter((n) => n.tagName === sel.toLowerCase());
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

test("unresolved Explore range omits time_range_hours until the scope is known (#980)", () => {
  const unresolved = resolveStandaloneTimeRange(false, false, 168);
  assert.equal(unresolved, null, "the display preset is not authoritative after the initial dashboard 503");
  assert.deepEqual(timeRangeArgument(unresolved), {});

  assert.deepEqual(timeRangeArgument(resolveStandaloneTimeRange(true, false, 24)), { time_range_hours: 24 });
  assert.deepEqual(timeRangeArgument(resolveStandaloneTimeRange(false, true, 72)), { time_range_hours: 72 });
});

test("pending Traces agent is selectable before dashboard data and reconciled afterward (#980)", () => {
  withFakeDom(() => {
    const select = document.createElement("select");
    setAgentSelectOptions(select, [], "share-link-agent");
    assert.equal(select.value, "share-link-agent");
    assert.deepEqual(select.children.map((option) => option.value), ["", "share-link-agent"]);

    setAgentSelectOptions(select, ["coder", "reviewer"], "coder");
    assert.equal(select.value, "coder");
    assert.deepEqual(select.children.map((option) => option.value), ["", "coder", "reviewer"]);
    assert.ok(!select.children.some((option) => option.value === "share-link-agent"));

    // A valid scoped agent absent from the unfiltered list remains visible.
    setAgentSelectOptions(select, ["coder"], "scoped-agent");
    assert.equal(select.value, "scoped-agent");
    assert.deepEqual(select.children.map((option) => option.value), ["", "coder", "scoped-agent"]);

    setAgentSelectOptions(select, ["a"], "");
    assert.equal(select.value, "");
    assert.deepEqual(select.children.map((option) => option.value), ["", "a"]);
  });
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
      data: [
        validBase,
        { ...validBase, trace_id: "t2", duration_ms: 0, events: 1, error_events: 0, agents: null },
        { trace_id: "t3", start_ts: "2026-08-06T00:00:00Z", events: 1, error_events: 0 },
      ],
    },
  });
  assert.equal(ok.length, 3);
  assert.equal(ok[0].trace_id, "t1");
  assert.equal(ok[1].agents, null, "agents: null must remain valid on trace rows");
  assert.equal(ok[2].duration_ms, undefined, "nullable/omitted duration_ms remains valid (rendered as —)");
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
  const state = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: "coder",
    authEpoch: 0,
  };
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
  assert.equal(o2.note, "Too many failed authentication attempts — retry in 45s. Cached dashboard panels show previously loaded data.");
  assert.equal(state.authRequired, false, "shared-IP 429 must not wipe an already-loaded dashboard");

  // 3. True 401 with loaded data still forces Sign in and preserves any pending agent push.
  const o3 = applyStandaloneDashboardFailure(state, 401, "Unauthorized", null, true, "billing", state.authEpoch);
  assert.equal(o3.action, "login");
  assert.equal(o3.note, "");
  assert.equal(state.authRequired, true);
  assert.equal(state.pendingAgent, "billing", "pending agent must survive a 401 before sign-in");

  // 4. Non-auth 500 error leaves authRequired untouched and preserves pending agent.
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

test("authoritative dashboard push clears stale pendingAgent and authEpoch suppresses delayed pre-login 401/429 (#636)", () => {
  // 1. Failed widget refresh restores a specific agent; a newer authoritative host push clears it.
  const specific = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(specific, 500, "tool error", null, true, "old_agent");
  assert.equal(specific.pendingAgent, "old_agent");
  applyAuthoritativeDashboardData(specific);
  assert.equal(specific.pendingAgent, undefined, "authoritative dashboard push must clear stale specific pendingAgent");
  assert.equal(specific.authRequired, false);

  // 2. Failed widget refresh restores the empty all-agents sentinel (""); authoritative host push clears it too.
  const allAgents = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(allAgents, 500, "tool error", null, true, "");
  assert.equal(allAgents.pendingAgent, "");
  applyAuthoritativeDashboardData(allAgents);
  assert.equal(allAgents.pendingAgent, undefined, "authoritative dashboard push must clear stale all-agents sentinel");

  // 3. Standalone login success clears authRequired, advances authEpoch, and preserves pendingAgent for post-login refresh().
  const loginState = {
    authRequired: true,
    authPromptNote: "Sign in",
    pendingAgent: "coder",
    authEpoch: 0,
  };
  applyStandaloneLoginSuccess(loginState);
  assert.equal(loginState.authRequired, false);
  assert.equal(loginState.authPromptNote, "");
  assert.equal(loginState.authEpoch, 1);
  assert.equal(loginState.pendingAgent, "coder", "standalone login must preserve #agent=... for post-login refresh");

  // 4. Delayed pre-login 401 AND shared-IP 429 (from authEpoch 0) must both be treated as stale after login (authEpoch 1).
  assert.equal(canOpenLoginPromptForEpoch(loginState, 0), false);
  assert.equal(canOpenLoginPromptForEpoch(loginState, 1), true);
  const late401 = applyStandaloneDashboardFailure(loginState, 401, "Unauthorized", null, true, undefined, 0);
  assert.equal(late401.action, "stale");
  assert.equal(loginState.authRequired, false, "late pre-login 401 must not replace signed-in view with Sign in");
  const late429 = applyStandaloneDashboardFailure(
    loginState,
    429,
    "Too many failed authentication attempts — retry shortly.",
    "45",
    true,
    undefined,
    0,
  );
  assert.equal(late429.action, "stale", "late pre-login shared-IP 429 must not paint a stale Retry-After banner after login");

  // 4b. Stale-epoch 401/429 must still restore pushedAgent when state.pendingAgent is undefined
  //     so a concurrent refresh() retry under the new epoch never drops #agent=...
  const staleAgentState = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 1,
  };
  const staleWithAgent = applyStandaloneDashboardFailure(staleAgentState, 401, "Unauthorized", null, true, "zeta", 0);
  assert.equal(staleWithAgent.action, "stale");
  assert.equal(staleAgentState.authRequired, false);
  assert.equal(staleAgentState.pendingAgent, "zeta", "stale-epoch failure must restore pushedAgent for retry");

  // 5. Restoring pushedAgent on an older failure must never overwrite a newer pendingAgent (including "").
  const newerSpecific = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: "newer_agent",
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(newerSpecific, 500, "stale error", null, true, "old_agent");
  assert.equal(newerSpecific.pendingAgent, "newer_agent");
  const newerAll = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: "",
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(newerAll, 500, "stale error", null, true, "old_agent");
  assert.equal(newerAll.pendingAgent, "");
});

test("hash agent resolution handles pending, unknown, and cleared #agent= transitions (#636)", () => {
  // Hash navigation while Sign-in is open: moving from #agent=coder to a fragment without agent clears pendingAgent.
  assert.deepEqual(resolveHashAgentUpdate("", "coder", [""]), {
    changed: true,
    selectValue: "",
    pendingAgent: undefined,
  });
  // Moving to a different not-yet-loaded agent updates pendingAgent.
  assert.deepEqual(resolveHashAgentUpdate("analyst", "coder", [""]), {
    changed: true,
    pendingAgent: "analyst",
  });
  // Changing range while #agent=coder is unchanged & not yet in <select> MUST preserve pendingAgent="coder".
  assert.deepEqual(resolveHashAgentUpdate("coder", "coder", [""]), {
    changed: false,
    pendingAgent: "coder",
  });
  // Once <select> already contains "coder", no pendingAgent override is needed.
  assert.deepEqual(resolveHashAgentUpdate("coder", "coder", ["", "coder"]), {
    changed: false,
    pendingAgent: undefined,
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

// ---- Behavioral standalone mcp-app.ts harness (executes real src/mcp-app.ts in an isolated VM)

let cachedAppBundle = null;
function getAppBundle() {
  if (!cachedAppBundle) {
    const res = esbuildSync({
      entryPoints: [path.join(root, "src", "mcp-app.ts")],
      bundle: true,
      write: false,
      format: "iife",
      platform: "browser",
      loader: { ".css": "empty" },
    });
    cachedAppBundle = res.outputFiles[0].text;
  }
  return cachedAppBundle;
}

function makeResponse(status, body, headers = {}) {
  const hdrs = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => hdrs.get(String(k).toLowerCase()) ?? null },
    async json() {
      if (body === undefined) throw new Error("empty body");
      return body;
    },
  };
}

function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function bootStandaloneApp({ hash = "", fetchImpl, getNow }) {
  const bodyEl = new FakeNode("body");
  const byId = new Map();
  const reg = (id, tag) => {
    const n = new FakeNode(tag);
    n.id = id;
    byId.set(id, n);
    bodyEl.appendChild(n);
    return n;
  };
  const rangeEl = reg("f-range", "select");
  const defaultOpt = new FakeNode("option", "Server default");
  defaultOpt.value = "server-default";
  rangeEl.appendChild(defaultOpt);
  for (const val of ["24", "72", "168", "720", "2160"]) {
    const o = new FakeNode("option", val);
    o.value = val;
    rangeEl.appendChild(o);
  }
  rangeEl.value = "server-default";
  const agentEl = reg("f-agent", "select");
  const allOpt = new FakeNode("option", "All agents");
  allOpt.value = "";
  agentEl.appendChild(allOpt);
  agentEl.value = "";

  const scopeEl = reg("scope-note", "div");
  const statusEl = reg("status-note", "span");
  const pulseWrapEl = reg("pulse-wrap", "div");
  const pulseEl = reg("pulse", "div");
  const tabsEl = reg("tabs", "nav");
  const viewEl = reg("view", "main");
  const footerEl = new FakeNode("footer");
  bodyEl.appendChild(footerEl);
  const footEl = reg("foot-note", "span");
  footerEl.appendChild(footEl);
  const tooltipEl = reg("tooltip", "div");

  const doc = {
    body: bodyEl,
    activeElement: bodyEl,
    createElement: (tag) => new FakeNode(tag.toLowerCase()),
    createElementNS: (_ns, tag) => new FakeNode(tag.toLowerCase()),
    createTextNode: (text) => new FakeNode("#text", String(text)),
    getElementById: (id) => byId.get(id) ?? walk(bodyEl).find((n) => n.id === id) ?? null,
    querySelector: (sel) => bodyEl.querySelector(sel),
    querySelectorAll: (sel) => bodyEl.querySelectorAll(sel),
  };

  const winListeners = new Map();
  const location = { protocol: "http:", hash };
  const history = {
    replaceState(_state, _title, url) {
      location.hash = String(url);
    },
  };
  const win = {
    innerWidth: 1024,
    innerHeight: 768,
    addEventListener(type, fn) {
      const list = winListeners.get(type) ?? [];
      list.push(fn);
      winListeners.set(type, list);
    },
    dispatch(type) {
      for (const fn of winListeners.get(type) ?? []) fn({ type });
    },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
  };
  win.parent = win;
  win.window = win;

  let lastClipboard = "";
  const timers = new Set();
  const ctx = vm.createContext({
    window: win,
    self: win,
    document: doc,
    location,
    history,
    navigator: {
      clipboard: {
        writeText: async (text) => {
          lastClipboard = String(text);
        },
      },
    },
    ResizeObserver: class {
      observe() {}
      disconnect() {}
    },
    CSS: { escape: (s) => String(s).replace(/[^\w-]/g, "\\$&") },
    URLSearchParams,
    AbortController,
    DOMException,
    fetch: (url, opts) => {
      const signal = opts?.signal;
      if (signal?.aborted) {
        return Promise.reject(new DOMException("Aborted", "AbortError"));
      }
      const p = Promise.resolve(fetchImpl(url, opts));
      if (!signal) return p;
      return new Promise((resolve, reject) => {
        const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
        signal.addEventListener("abort", onAbort, { once: true });
        p.then(
          (v) => {
            signal.removeEventListener("abort", onAbort);
            resolve(v);
          },
          (err) => {
            signal.removeEventListener("abort", onAbort);
            reject(err);
          },
        );
      });
    },
    setTimeout: (fn, ms) => {
      const t = setTimeout(() => {
        timers.delete(t);
        fn();
      }, ms);
      timers.add(t);
      return t;
    },
    clearTimeout: (t) => {
      timers.delete(t);
      clearTimeout(t);
    },
    requestAnimationFrame: (fn) => fn(0),
    ...(getNow
      ? {
          Date: class FakeDate extends Date {
            static now() {
              return getNow();
            }
          },
        }
      : {}),
    console,
  });

  vm.runInContext(getAppBundle(), ctx);

  return {
    viewEl,
    statusEl,
    scopeEl,
    rangeEl,
    agentEl,
    tabsEl,
    pulseWrapEl,
    pulseEl,
    footerEl,
    footEl,
    tooltipEl,
    location,
    navigateHash(nextHash) {
      location.hash = nextHash;
      win.dispatch("hashchange");
    },
    triggerResize() {
      win.dispatch("resize");
    },
    getClipboard() {
      return lastClipboard;
    },
    cleanup() {
      for (const t of timers) clearTimeout(t);
      timers.clear();
    },
  };
}

const flushMicrotasks = () => new Promise((r) => setTimeout(r, 15));

test("behavioral: failed initial /api/dashboard (503) unblocks Traces, trace drill-down, and Ask omitting time_range_hours (#636)", async () => {
  const calls = [];
  const askBodies = [];
  const dashDeferred = makeDeferred();
  const traceRow = {
    trace_id: "trace-503-ok",
    start_ts: "2026-12-21T10:00:00Z",
    last_ts: "2026-12-21T10:00:02Z",
    duration_ms: 2000,
    events: 2,
    error_events: 0,
    agents: "coder",
  };
  const traceEvents = [
    {
      timestamp: "2026-12-21T10:00:00Z",
      event_type: "AGENT_STARTING",
      agent: "coder",
      span_id: "sp-503",
      parent_span_id: null,
      latency_ms: null,
    },
    {
      timestamp: "2026-12-21T10:00:02Z",
      event_type: "AGENT_COMPLETED",
      agent: "coder",
      span_id: "sp-503",
      parent_span_id: null,
      latency_ms: 2000,
    },
  ];
  const app = bootStandaloneApp({
    hash: "#view=traces",
    fetchImpl: async (url, opts) => {
      const u = String(url);
      calls.push(u);
      if (u.startsWith("api/dashboard")) return dashDeferred.promise;
      if (u.startsWith("api/traces")) return makeResponse(200, { data: [traceRow] });
      if (u.startsWith("api/trace?")) return makeResponse(200, { data: traceEvents, truncated: false });
      if (u === "api/ask") {
        askBodies.push(JSON.parse(opts?.body ?? "{}"));
        return makeResponse(200, {
          data: {
            question: "top errors?",
            answer: "No major errors in the default window.",
            steps: [],
            sql: null,
            schema: [],
            rows: [],
            followups: [],
          },
        });
      }
      throw new Error(`unexpected fetch: ${url}`);
    },
  });
  try {
    await flushMicrotasks();
    // Traces loads in parallel omitting time_range_hours (so server applies BQAA_DEFAULT_HOURS).
    const traceListCalls = calls.filter((u) => u.startsWith("api/traces"));
    assert.equal(traceListCalls.length, 1);
    assert.ok(!traceListCalls[0].includes("time_range_hours="), `expected omitted time_range_hours, got ${traceListCalls[0]}`);
    assert.match(app.viewEl.textContent, /trace-503-ok/);

    // Initial /api/dashboard fails with a non-auth 503:
    dashDeferred.resolve(makeResponse(503, { error: "Server busy" }));
    await flushMicrotasks();

    assert.equal(calls.filter((u) => u.startsWith("api/traces")).length, 1);
    assert.match(app.viewEl.textContent, /trace-503-ok/);
    assert.match(app.statusEl.textContent, /Load failed: Server busy/);

    // Clicking the listed trace opens /api/trace WITHOUT time_range_hours and renders its waterfall events.
    const traceBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.title === "trace-503-ok");
    assert.ok(traceBtn, "trace drill-down button must render");
    traceBtn.click();
    await flushMicrotasks();
    const traceDetailCalls = calls.filter((u) => u.startsWith("api/trace?"));
    assert.deepEqual(traceDetailCalls, ["api/trace?trace_id=trace-503-ok"]);
    const traceCard = walk(app.viewEl).find((n) => n.id === "trace-card");
    assert.ok(traceCard, "trace waterfall card must render");
    assert.match(traceCard.textContent, /AGENT_STARTING/);
    assert.match(traceCard.textContent, /AGENT_COMPLETED/);

    // Toggling "errors only" refetches /api/traces?errors_only=1 (still omitting time_range_hours).
    const cb = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "checkbox");
    assert.ok(cb, "errors-only checkbox must be rendered");
    cb.checked = true;
    cb.dispatchEvent({ type: "change" });
    await flushMicrotasks();
    assert.equal(calls.at(-1), "api/traces?errors_only=1");

    // Switching to Ask and submitting a question also omits time_range_hours so Ask matches BQAA_DEFAULT_HOURS.
    const askTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
    assert.ok(askTab);
    askTab.click();
    await flushMicrotasks();
    const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
    const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
    assert.ok(askInput && askBtn);
    askInput.value = "top errors?";
    askInput.dispatchEvent({ type: "input" });
    askBtn.click();
    await flushMicrotasks();
    assert.equal(askBodies.length, 1);
    assert.equal("time_range_hours" in askBodies[0], false, "Ask must omit time_range_hours after failed initial dashboard load");
    assert.match(app.viewEl.textContent, /\(server default\)/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: signing in on #view=traces with BQAA_DEFAULT_HOURS=6 omits time_range_hours and restamps once 6h arrives (#636)", async () => {
  const calls = [];
  const postLoginDash = makeDeferred();
  let authed = false;
  const end = new Date("2026-12-21T12:00:00Z");
  const start6h = new Date(end.getTime() - 6 * 3_600_000);
  const dash6h = mockDashboard(start6h, end, "hour", null);

  const app = bootStandaloneApp({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      const u = String(url);
      calls.push(u);
      if (u.startsWith("api/dashboard")) {
        if (!authed) return makeResponse(401, { error: "Unauthorized" });
        return postLoginDash.promise;
      }
      if (u === "auth/login") {
        authed = true;
        return makeResponse(204, undefined);
      }
      if (u.startsWith("api/traces")) {
        if (!authed) return makeResponse(401, { error: "Unauthorized" });
        return makeResponse(200, { data: [] });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Sign in/);

    const callsBeforeLogin = calls.length;
    // Enter token and submit login:
    const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    const btn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
    assert.ok(input && btn);
    input.value = "s3cret";
    input.dispatchEvent({ type: "input" });
    btn.click();
    await flushMicrotasks();

    // Sign-in form is torn down & input wiped immediately; post-login /api/traces omits time_range_hours (never 168h).
    assert.equal(input.value, "", "plaintext token input must be cleared immediately on login");
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
    const postLoginTraces = calls.slice(callsBeforeLogin).filter((u) => u.startsWith("api/traces"));
    assert.deepEqual(
      postLoginTraces,
      ["api/traces?"],
      "post-login /api/traces must omit time_range_hours instead of forcing 168h",
    );

    // Dashboard returns 6h window -> server-default trace list is re-stamped (no duplicate refetch).
    postLoginDash.resolve(makeResponse(200, { data: dash6h }));
    await flushMicrotasks();
    assert.deepEqual(
      calls.slice(callsBeforeLogin).filter((u) => u.startsWith("api/traces")),
      ["api/traces?"],
    );
    assert.equal(app.rangeEl.value, "6");
  } finally {
    app.cleanup();
  }
});

test("behavioral: hash range change while first #agent=coder load is pending or failed (503) preserves agent=coder (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const start72h = new Date(end.getTime() - 72 * 3_600_000);
  const dash72hCoder = mockDashboard(start72h, end, "hour", "coder");

  // Case A: range change while the first load is still in flight
  {
    const calls = [];
    const firstDash = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=overview&range=24&agent=coder",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (calls.length === 1) return firstDash.promise;
        return makeResponse(200, { data: dash72hCoder });
      },
    });
    try {
      await flushMicrotasks();
      assert.deepEqual(calls, ["api/dashboard?time_range_hours=24&agent=coder"]);
      app.navigateHash("#view=overview&range=72&agent=coder");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(calls.length, 2);
      assert.equal(
        calls[1],
        "api/dashboard?time_range_hours=72&agent=coder",
        "changing hash range while first load is pending must preserve agent=coder",
      );
      assert.match(app.location.hash, /agent=coder/);
      assert.equal(app.agentEl.value, "coder");
    } finally {
      app.cleanup();
    }
  }

  // Case B: range change after the first load failed with 503
  {
    const calls = [];
    const app = bootStandaloneApp({
      hash: "#view=overview&range=24&agent=coder",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (calls.length === 1) return makeResponse(503, { error: "Server busy" });
        return makeResponse(200, { data: dash72hCoder });
      },
    });
    try {
      await flushMicrotasks();
      assert.deepEqual(calls, ["api/dashboard?time_range_hours=24&agent=coder"]);
      assert.match(app.statusEl.textContent, /Load failed: Server busy/);
      app.navigateHash("#view=overview&range=72&agent=coder");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(calls.length, 2);
      assert.equal(
        calls[1],
        "api/dashboard?time_range_hours=72&agent=coder",
        "changing hash range after first load failed with 503 must preserve agent=coder",
      );
      assert.match(app.location.hash, /agent=coder/);
      assert.equal(app.agentEl.value, "coder");
    } finally {
      app.cleanup();
    }
  }

  // Case C: switching tabs (syncHash) and changing the rangeEl dropdown while first #agent=coder load is pending
  {
    const calls = [];
    const firstDash = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=overview&range=24&agent=coder",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/dashboard") && calls.filter((c) => c.startsWith("api/dashboard")).length === 1) {
          return firstDash.promise;
        }
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
        return makeResponse(200, { data: dash72hCoder });
      },
    });
    try {
      await flushMicrotasks();
      assert.deepEqual(calls, ["api/dashboard?time_range_hours=24&agent=coder"]);

      // Tab click calls syncHash(), which must keep agent=coder in the URL hash while in-flight.
      const tracesTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Traces");
      assert.ok(tracesTab);
      tracesTab.click();
      await flushMicrotasks();
      assert.match(app.location.hash, /agent=coder/, "tab switch syncHash must preserve pending/in-flight agent");

      // Changing the rangeEl dropdown must also preserve pending #agent=coder.
      app.rangeEl.value = "72";
      app.rangeEl.dispatchEvent({ type: "change" });
      await new Promise((r) => setTimeout(r, 320));
      const dashCalls = calls.filter((c) => c.startsWith("api/dashboard"));
      assert.equal(dashCalls.length, 2);
      assert.equal(
        dashCalls[1],
        "api/dashboard?time_range_hours=72&agent=coder",
        "dropdown range change while first load is pending must preserve agent=coder",
      );
      assert.match(app.location.hash, /agent=coder/);
      assert.equal(app.agentEl.value, "coder");
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: late pre-login trace 401 cannot overwrite signed-in view and hash clears pendingAgent & traceCard (#636)", async () => {
  // Part A: delayed pre-login /api/traces 401 cannot overwrite signed-in Overview, and hash clears pendingAgent while gated.
  {
    const calls = [];
    const lateTrace = makeDeferred();
    let dashCount = 0;
    const end = new Date("2026-12-21T12:00:00Z");
    const start24h = new Date(end.getTime() - 24 * 3_600_000);
    const dash24hAll = mockDashboard(start24h, end, "hour", null);

    const app = bootStandaloneApp({
      hash: "#view=traces&range=24&agent=coder",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/traces")) return lateTrace.promise;
        if (u.startsWith("api/dashboard")) {
          dashCount++;
          if (dashCount === 1) return makeResponse(401, { error: "Unauthorized" });
          return makeResponse(200, { data: dash24hAll });
        }
        if (u === "auth/login") return makeResponse(204, undefined);
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);
      assert.ok(calls.some((u) => u === "api/traces?time_range_hours=24&agent=coder"));

      const callsBeforeHash = calls.length;
      app.navigateHash("#view=overview&range=24");
      await flushMicrotasks();
      assert.equal(calls.length, callsBeforeHash, "hashchange while gated must not fire an unauthenticated refresh");

      const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const btn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      input.value = "s3cret";
      input.dispatchEvent({ type: "input" });
      btn.click();
      await flushMicrotasks();
      assert.equal(calls.at(-1), "api/dashboard?time_range_hours=24");
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

      lateTrace.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
      assert.equal(app.statusEl.textContent, "");
    } finally {
      app.cleanup();
    }
  }

  // Part B: opening a trace waterfall, hitting 401 on Ask (leaving traceCard open behind Sign-in),
  // changing scope via hash while Sign-in is open, and signing in must clear the stale trace waterfall.
  {
    const end = new Date("2026-12-21T12:00:00Z");
    const start24h = new Date(end.getTime() - 24 * 3_600_000);
    const dash24h = mockDashboard(start24h, end, "hour", null);
    const traceRow = {
      trace_id: "trace-old-scope",
      start_ts: "2026-12-21T10:00:00Z",
      last_ts: "2026-12-21T10:00:02Z",
      duration_ms: 2000,
      events: 2,
      error_events: 0,
      agents: "coder",
    };
    const traceEvents = [
      {
        timestamp: "2026-12-21T10:00:00Z",
        event_type: "AGENT_STARTING",
        agent: "coder",
        span_id: "sp1",
        parent_span_id: null,
        latency_ms: null,
      },
      {
        timestamp: "2026-12-21T10:00:02Z",
        event_type: "AGENT_COMPLETED",
        agent: "coder",
        span_id: "sp1",
        parent_span_id: null,
        latency_ms: 2000,
      },
    ];
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) return makeResponse(200, { data: dash24h });
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [traceRow] });
        if (u.startsWith("api/trace?")) return makeResponse(200, { data: traceEvents, truncated: false });
        if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(204, undefined);
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      // 1. Open trace waterfall on Traces tab:
      const traceBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.title === "trace-old-scope");
      assert.ok(traceBtn, "trace button must render");
      traceBtn.click();
      await flushMicrotasks();
      assert.ok(walk(app.viewEl).some((n) => n.id === "trace-card"), "trace waterfall card must open");

      // 2. Switch to Ask tab (traceCard remains in state scoped to view="traces") and submit a question
      //    that hits 401 -> opens Sign-in WITHOUT clearing traceCard.
      const askTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      assert.ok(askTab);
      askTab.click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      assert.ok(askInput && askBtn);
      askInput.value = "top errors?";
      askInput.dispatchEvent({ type: "input" });
      askBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      // 3. While Sign-in is open, navigate hash to a different Traces scope (#view=traces&range=72)
      //    -> MUST invalidate the stale traceCard so it does not reappear on Traces after sign-in.
      app.navigateHash("#view=traces&range=72");
      await flushMicrotasks();

      // 4. Sign in -> signed-in Traces view must NOT resurrect the stale trace-old-scope waterfall.
      const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const btn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      input.value = "s3cret";
      input.dispatchEvent({ type: "input" });
      btn.click();
      await flushMicrotasks();
      assert.ok(!walk(app.viewEl).some((n) => n.id === "trace-card"), "stale trace waterfall must be invalidated on scope change during Sign-in");
      assert.equal(app.statusEl.textContent, "");
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: gated hashchange clears Explore estimate/table and superseded refresh 401; login clears stuck Explore/trace loaders (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const dash720h = mockDashboard(new Date(end.getTime() - 720 * 3_600_000), end, "day", null);
  const widgetSpec = { v: 1, measure: "events", dimension: "agent", granularity: "hour", filters: {} };

  // Part A: Explore estimate & result table at 24h -> 401 -> hash navigates to 720h -> Sign in -> old estimate & table cleared.
  {
    const calls = [];
    const app = bootStandaloneApp({
      hash: "#view=explore&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/dashboard?time_range_hours=720")) return makeResponse(200, { data: dash720h });
        if (u.startsWith("api/dashboard")) return makeResponse(200, { data: dash24h });
        if (u.startsWith("api/widget?") && u.includes("dry_run=1")) {
          return makeResponse(200, {
            data: { spec: widgetSpec, window: { start: dash24h.meta.start, end: dash24h.meta.end }, rows: [], dry_run: true, estimated_bytes: 12_345_678, source: "mock" },
          });
        }
        if (u.startsWith("api/widget?")) {
          return makeResponse(200, {
            data: {
              spec: widgetSpec,
              window: { start: dash24h.meta.start, end: dash24h.meta.end },
              rows: [{ dim: "alpha-24h", value: 42 }],
              bytes_processed: 12_345_678,
              source: "mock",
            },
          });
        }
        if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(204, undefined);
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const estBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Estimate scan");
      assert.ok(estBtn);
      estBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /12\.3 MB scan/);

      const runBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Run query");
      assert.ok(runBtn);
      runBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /alpha-24h/);

      // Trigger 401 on Ask -> Sign-in opens
      const askTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askTab.click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askInput.value = "check";
      askInput.dispatchEvent({ type: "input" });
      askBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      // Navigate hash to 720h while Sign-in is open (must NOT fire unauthenticated refresh)
      const callsBefore = calls.length;
      app.navigateHash("#view=explore&range=720");
      await flushMicrotasks();
      assert.equal(calls.length, callsBefore, "gated hashchange must not fire an unauthenticated refresh");

      // Sign in -> header reflects 30 days and old 24h Explore estimate & table are gone
      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const loginBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      pw.value = "s3cret";
      pw.dispatchEvent({ type: "input" });
      loginBtn.click();
      await flushMicrotasks();
      assert.match(app.scopeEl.textContent, /last 30 days/);
      assert.ok(!app.viewEl.textContent.includes("12.3 MB scan"), "stale 24h Explore scan estimate must be cleared");
      assert.ok(!app.viewEl.textContent.includes("alpha-24h"), "stale 24h Explore result table must be cleared");
    } finally {
      app.cleanup();
    }
  }

  // Part B: resetStandaloneInflightAfterLogin clears stuck "Estimating…" and "Loading trace…" indicators.
  {
    const dashWithTrace = {
      ...dash24h,
      topSessions: [{ ...dash24h.topSessions[0], trace_ids: ["trace-stuck-1"] }],
    };
    const pendingWidget = makeDeferred();
    const pendingTrace = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=explore&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) return makeResponse(200, { data: dashWithTrace });
        if (u.startsWith("api/widget?")) return pendingWidget.promise;
        if (u.startsWith("api/trace?")) return pendingTrace.promise;
        if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(204, undefined);
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const estBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Estimate scan");
      estBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Estimating…/);

      const tokensTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Tokens");
      tokensTab.click();
      await flushMicrotasks();
      const viewTraceBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "View");
      assert.ok(viewTraceBtn);
      viewTraceBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Loading trace…/);

      const askTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askTab.click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askInput.value = "open gate";
      askInput.dispatchEvent({ type: "input" });
      askBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const loginBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      pw.value = "s3cret";
      pw.dispatchEvent({ type: "input" });
      loginBtn.click();
      await flushMicrotasks();

      const exploreTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Explore");
      exploreTab.click();
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("Estimating…"), "post-login reset must clear stuck Estimating… indicator");

      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Tokens").click();
      await flushMicrotasks();
      assert.ok(!walk(app.viewEl).some((n) => n.id === "trace-card"), "post-login reset must clear still-loading trace card");
    } finally {
      app.cleanup();
    }
  }

  // Part C: gated hashchange invalidates a delayed refresh 401 so a removed #agent=coder cannot be restored on sign-in.
  {
    const calls = [];
    const delayedDash = makeDeferred();
    let dashCount = 0;
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24&agent=coder",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/dashboard")) {
          dashCount++;
          if (dashCount === 1) return delayedDash.promise;
          return makeResponse(200, { data: dash24h });
        }
        if (u.startsWith("api/traces")) return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(204, undefined);
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);
      // Navigate hash removing agent=coder while the initial refresh is still in flight
      app.navigateHash("#view=overview&range=24");
      await flushMicrotasks();
      // Even if the delayed refresh resolves with 401, it was aborted & superseded by gated hashchange
      delayedDash.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();

      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const loginBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      pw.value = "s3cret";
      pw.dispatchEvent({ type: "input" });
      loginBtn.click();
      await flushMicrotasks();
      assert.equal(calls.at(-1), "api/dashboard?time_range_hours=24", "delayed 401 must not restore removed #agent=coder");
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: concurrent auth-flip stale 401/429 does not reopen Sign-in, preserves #agent=, and recovers refresh/Ask/Explore/Trace (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24hBase = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const dash72hZeta = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", "zeta");
  const dash720h = mockDashboard(new Date(end.getTime() - 720 * 3_600_000), end, "day", null);
  const traceEvents = [
    {
      timestamp: "2026-12-21T10:00:00Z",
      event_type: "AGENT_STARTING",
      agent: "zeta",
      span_id: "sp-race",
      parent_span_id: null,
      latency_ms: null,
    },
    {
      timestamp: "2026-12-21T10:00:01Z",
      event_type: "AGENT_COMPLETED",
      agent: "zeta",
      span_id: "sp-race",
      parent_span_id: null,
      latency_ms: 1000,
    },
  ];
  const throttleBody = { error: "Too many failed authentication attempts — retry shortly." };

  // Part A: data loaded -> concurrent refresh (401, #agent=zeta), Ask (429), Explore Estimate (401)
  //         -> showTrace 401 opens Sign-in -> /api/traces 200 clears gate (bumping authEpoch without aborting)
  //         -> stale responses settle -> Sign-in stays closed, refresh retries preserving #agent=zeta,
  //            and Explore/Ask recover with neutral retryable messages instead of staying stuck or silent.
  {
    const dashWithTrace = {
      ...dash24hBase,
      topSessions: [{ ...dash24hBase.topSessions[0], trace_ids: ["trace-gate-1"] }],
    };
    const dashZetaCalls = [];
    const dashStale401 = makeDeferred();
    const tracesOk = makeDeferred();
    const askStale429 = makeDeferred();
    const estStale401 = makeDeferred();

    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dashWithTrace });
        if (u === "api/traces?time_range_hours=24") return makeResponse(200, { data: [] });
        if (u === "api/dashboard?time_range_hours=72&agent=zeta") {
          dashZetaCalls.push(u);
          return dashZetaCalls.length === 1 ? dashStale401.promise : makeResponse(200, { data: dash72hZeta });
        }
        if (u === "api/traces?time_range_hours=72&agent=zeta") return tracesOk.promise;
        if (u === "api/ask") return askStale429.promise;
        if (u.startsWith("api/widget?") && u.includes("dry_run=1")) return estStale401.promise;
        if (u.startsWith("api/trace?")) return makeResponse(401, { error: "Unauthorized" });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      // Start refresh (#agent=zeta) + tracesOk at authEpoch 0
      app.navigateHash("#view=traces&range=72&agent=zeta");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(dashZetaCalls.length, 1);

      // Start Ask and Explore Estimate at authEpoch 0
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askInput.value = "why slow?";
      askInput.dispatchEvent({ type: "input" });
      askBtn.click();
      await flushMicrotasks();

      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Explore").click();
      await flushMicrotasks();
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Estimate scan").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Estimating…/);

      // Open Sign-in at authEpoch 0 via showTrace 401
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Tokens").click();
      await flushMicrotasks();
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "View").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      // Concurrent /api/traces 200 clears Sign-in and bumps authEpoch 0 -> 1 (without aborting older requests)
      tracesOk.resolve(makeResponse(200, { data: [] }));
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

      // Older epoch-0 responses now settle (NOT aborted — genuinely exercise stale-epoch branches)
      dashStale401.resolve(makeResponse(401, { error: "Unauthorized" }));
      askStale429.resolve(makeResponse(429, throttleBody, { "retry-after": "30" }));
      estStale401.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();

      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"), "stale 401/429 must not reopen Sign-in");
      assert.equal(dashZetaCalls.length, 2, "stale refresh must retry once under the new authEpoch preserving #agent=zeta");
      assert.equal(app.rangeEl.value, "72");
      assert.equal(app.agentEl.value, "zeta");
      assert.match(app.location.hash, /agent=zeta/);
      assert.equal(app.statusEl.textContent, "");

      // Explore is not stuck on "Estimating…"
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Explore").click();
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("Estimating…"));
      assert.match(app.viewEl.textContent, /Session updated — click Estimate scan to retry/);

      // Ask is neither silent nor stuck disabled
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Session updated — retry your question/);
      const askBtnAfter = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      assert.ok(askBtnAfter && !askBtnAfter.disabled, "Ask button must be re-enabled after stale settlement");
    } finally {
      app.cleanup();
    }
  }

  // Part B: refresh 429 (#agent=zeta), Explore Run 429, showTrace 401 retry, AND fetchTracesList 401 retry.
  {
    const dashWithTrace = {
      ...dash24hBase,
      topSessions: [{ ...dash24hBase.topSessions[0], trace_ids: ["trace-race-2"] }],
    };
    const dashZetaCalls = [];
    const traceDetailCalls = [];
    const traces720Calls = [];
    const dashStale429 = makeDeferred();
    const tracesOk = makeDeferred();
    const runStale429 = makeDeferred();
    const traceDetailStale401 = makeDeferred();
    const dash720Ok = makeDeferred();
    const traces720Stale401 = makeDeferred();
    const recoveredRow = {
      trace_id: "trace-720-recovered",
      start_ts: "2026-12-21T10:00:00Z",
      last_ts: "2026-12-21T10:00:01Z",
      duration_ms: 1000,
      events: 2,
      error_events: 0,
      agents: "coder",
    };

    const app = bootStandaloneApp({
      hash: "#view=tokens&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dashWithTrace });
        if (u === "api/dashboard?time_range_hours=72&agent=zeta") {
          dashZetaCalls.push(u);
          return dashZetaCalls.length === 1 ? dashStale429.promise : makeResponse(200, { data: dash72hZeta });
        }
        if (u === "api/traces?time_range_hours=72&agent=zeta") return tracesOk.promise;
        if (u.startsWith("api/widget?")) return runStale429.promise;
        if (u === "api/trace?trace_id=trace-race-2&time_range_hours=72") {
          traceDetailCalls.push(u);
          return traceDetailCalls.length === 1
            ? traceDetailStale401.promise
            : makeResponse(200, { data: traceEvents, truncated: false });
        }
        if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
        if (u === "api/dashboard?time_range_hours=720") return dash720Ok.promise;
        if (u === "api/traces?time_range_hours=720") {
          traces720Calls.push(u);
          return traces720Calls.length === 1
            ? traces720Stale401.promise
            : makeResponse(200, { data: [recoveredRow] });
        }
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      // Start refresh (#agent=zeta) + tracesOk at authEpoch 0
      app.navigateHash("#view=traces&range=72&agent=zeta");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(dashZetaCalls.length, 1);

      // Start Explore Run and showTrace at authEpoch 0
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Explore").click();
      await flushMicrotasks();
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Run query").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Running…/);

      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Tokens").click();
      await flushMicrotasks();
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "View").click();
      await flushMicrotasks();
      assert.equal(traceDetailCalls.length, 1);
      assert.match(app.viewEl.textContent, /Loading trace…/);

      // Open Sign-in at authEpoch 0 via Ask 401
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askInput.value = "open gate";
      askInput.dispatchEvent({ type: "input" });
      askBtn.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      // /api/traces 200 clears Sign-in, bumping authEpoch 0 -> 1
      tracesOk.resolve(makeResponse(200, { data: [] }));
      await flushMicrotasks();

      // Settle stale refresh 429, Explore Run 429, and showTrace 401
      dashStale429.resolve(makeResponse(429, throttleBody, { "retry-after": "45" }));
      runStale429.resolve(makeResponse(429, throttleBody, { "retry-after": "45" }));
      traceDetailStale401.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();

      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
      assert.equal(dashZetaCalls.length, 2, "stale 429 refresh must retry preserving #agent=zeta");
      assert.equal(app.agentEl.value, "zeta");
      assert.equal(app.statusEl.textContent, "", "stale 429 must not paint a Retry-After banner");
      assert.equal(traceDetailCalls.length, 2, "stale showTrace 401 must retry once under the new authEpoch");

      // Explore Run cleared "Running…" with retryable note
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Explore").click();
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("Running…"));
      assert.match(app.viewEl.textContent, /Session updated — click Run query to retry/);

      // Tokens tab still owns the retried waterfall card and rendered its events
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Tokens").click();
      await flushMicrotasks();
      const traceCard = walk(app.viewEl).find((n) => n.id === "trace-card");
      assert.ok(traceCard, "retried trace waterfall must remain on its originating Tokens tab");
      assert.match(traceCard.textContent, /AGENT_STARTING/);

      // Exercise fetchTracesList stale-epoch retry: start 720h refresh + traces at authEpoch 1 ->
      // Ask 401 opens Sign-in -> switch back to Traces -> dashboard 200 bumps authEpoch 1 -> 2 ->
      // older traces 401 hits handled.stale and retries once under authEpoch 2.
      app.navigateHash("#view=traces&range=720");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(traces720Calls.length, 1);

      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      const askInput2 = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      const askBtn2 = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask");
      askInput2.value = "open gate 2";
      askInput2.dispatchEvent({ type: "input" });
      askBtn2.click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Traces").click();
      await flushMicrotasks();

      dash720Ok.resolve(makeResponse(200, { data: dash720h }));
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

      traces720Stale401.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();
      assert.equal(traces720Calls.length, 2, "stale /api/traces 401 must retry once under the new authEpoch");
      assert.ok(
        walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-720-recovered"),
        "retried /api/traces must render trace-720-recovered row",
      );
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: shared Traces URL after 503 keeps Server default and omits range; reopening preserves BQAA_DEFAULT_HOURS (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash6h = mockDashboard(new Date(end.getTime() - 6 * 3_600_000), end, "hour", null);
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const traceRow = {
    trace_id: "trace-6h-default",
    start_ts: "2026-12-21T10:00:00Z",
    last_ts: "2026-12-21T10:00:01Z",
    duration_ms: 1000,
    events: 2,
    error_events: 0,
    agents: "coder",
  };

  // Session 1: #view=overview with no explicit range -> initial dashboard fails 503 -> switch to Traces.
  let sharedHash = "";
  {
    const calls = [];
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/dashboard")) return makeResponse(503, { error: "Server busy" });
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [traceRow] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.equal(app.rangeEl.value, "server-default", "selector must show Server default instead of 168h preset before window is known");
      assert.equal(app.rangeEl.options[0].textContent, "Server default");

      const tracesTab = walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Traces");
      assert.ok(tracesTab);
      tracesTab.click();
      await flushMicrotasks();

      const traceCalls = calls.filter((u) => u.startsWith("api/traces"));
      assert.deepEqual(traceCalls, ["api/traces?"]);
      assert.equal(app.rangeEl.value, "server-default");
      assert.equal(app.location.hash, "#view=traces", "shared Traces URL after 503 must omit range=168");
      sharedHash = app.location.hash;
    } finally {
      app.cleanup();
    }
  }

  // Session 2: reopen the generated shared URL on a server configured with BQAA_DEFAULT_HOURS=6.
  {
    const calls = [];
    const dashDeferred = makeDeferred();
    let dashCount = 0;
    const app = bootStandaloneApp({
      hash: sharedHash,
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/dashboard")) {
          dashCount++;
          if (dashCount === 1) return dashDeferred.promise;
          return makeResponse(200, { data: dash72h });
        }
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [traceRow] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.ok(calls.includes("api/dashboard?"), "reopened URL must still omit time_range_hours instead of forcing 168h");
      assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?"]);
      assert.equal(app.rangeEl.value, "server-default");

      dashDeferred.resolve(makeResponse(200, { data: dash6h }));
      await flushMicrotasks();
      assert.deepEqual(
        calls.filter((u) => u.startsWith("api/traces")),
        ["api/traces?"],
        "loaded server-default trace list must be re-stamped to 6h without refetching",
      );
      assert.equal(app.rangeEl.value, "6");
      assert.equal(app.rangeEl.options.find((o) => o.value === "6")?.textContent, "Last 6 h");
      assert.equal(app.location.hash, "#view=traces", "non-preset server default must remain omitted from URL hash");

      // Explicitly picking a preset replaces Server default and writes range=72 to the hash.
      app.rangeEl.value = "72";
      app.rangeEl.dispatchEvent({ type: "change" });
      await new Promise((r) => setTimeout(r, 320));
      assert.ok(calls.includes("api/dashboard?time_range_hours=72"));
      assert.ok(!app.rangeEl.options.some((o) => o.value === "server-default"), "Server default option must clear once a preset is chosen");
      assert.match(app.location.hash, /range=72/);
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: replacement refresh during sign-in and double-Enter preserve #agent= (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24hCoder = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", "coder");
  const dashCalls = [];
  let loginCalls = 0;
  const initialDash = makeDeferred();
  const loginDeferred = makeDeferred();
  let tracesCount = 0;

  const app = bootStandaloneApp({
    hash: "#view=traces&range=24&agent=coder",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCalls.push(u);
        return dashCalls.length === 1 ? initialDash.promise : makeResponse(200, { data: dash24hCoder });
      }
      if (u.startsWith("api/traces")) {
        tracesCount++;
        return tracesCount === 1 ? makeResponse(401, { error: "Unauthorized" }) : makeResponse(200, { data: [] });
      }
      if (u === "auth/login") {
        loginCalls++;
        return loginDeferred.promise;
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.deepEqual(dashCalls, ["api/dashboard?time_range_hours=24&agent=coder"]);
    assert.match(app.viewEl.textContent, /Sign in/);

    // Press Enter twice while POST /auth/login is in flight
    const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    assert.ok(pw);
    pw.value = "s3cret";
    pw.dispatchEvent({ type: "input" });
    pw.dispatchEvent({ type: "keydown", key: "Enter" });
    pw.dispatchEvent({ type: "keydown", key: "Enter" });
    await flushMicrotasks();
    assert.equal(loginCalls, 1, "double-Enter while Sign in is disabled must not fire duplicate /auth/login requests");

    loginDeferred.resolve(makeResponse(204, undefined));
    await flushMicrotasks();
    assert.deepEqual(
      dashCalls,
      [
        "api/dashboard?time_range_hours=24&agent=coder",
        "api/dashboard?time_range_hours=24&agent=coder",
      ],
      "replacement refresh during sign-in must carry inflightAgent instead of dropping #agent=coder",
    );
    assert.equal(app.agentEl.value, "coder");
    assert.match(app.location.hash, /agent=coder/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: late /api/traces 200 after dashboard 401 dismisses Sign-in and refreshes Overview (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24hAll = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const dash72hAll = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const dash72Calls = [];
  const dash72Deferred = makeDeferred();
  const traces72Deferred = makeDeferred();

  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24hAll });
      if (u === "api/traces?time_range_hours=24") return makeResponse(200, { data: [] });
      if (u === "api/dashboard?time_range_hours=72") {
        dash72Calls.push(u);
        return dash72Calls.length === 1 ? dash72Deferred.promise : makeResponse(200, { data: dash72hAll });
      }
      if (u === "api/traces?time_range_hours=72") return traces72Deferred.promise;
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.scopeEl.textContent, /last 24 h/);

    app.navigateHash("#view=traces&range=72");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(dash72Calls.length, 1);

    dash72Deferred.resolve(makeResponse(401, { error: "Unauthorized" }));
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Sign in/);

    traces72Deferred.resolve(makeResponse(200, { data: [] }));
    await flushMicrotasks();
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
    assert.equal(dash72Calls.length, 2, "late traces 200 after dashboard 401 must trigger a fresh dashboard refresh");
    assert.match(app.scopeEl.textContent, /last 3 days/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: failed sign-in on same prompt displays error, re-enables button, and succeeds on retry (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  let dashCount = 0;
  let loginCalls = 0;
  const app = bootStandaloneApp({
    hash: "#view=overview&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCount++;
        return dashCount === 1 ? makeResponse(401, { error: "Unauthorized" }) : makeResponse(200, { data: dash24h });
      }
      if (u === "auth/login") {
        loginCalls++;
        return loginCalls === 1 ? makeResponse(401, { error: "Invalid token" }) : makeResponse(204, undefined);
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    const btn = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
    assert.ok(pw && btn);
    pw.value = "wrong";
    pw.dispatchEvent({ type: "input" });
    btn.click();
    await flushMicrotasks();

    assert.equal(loginCalls, 1);
    assert.equal(btn.disabled, false, "Sign in button must re-enable after failed login on same prompt");
    assert.match(app.viewEl.textContent, /Invalid token/);

    pw.value = "good";
    pw.dispatchEvent({ type: "input" });
    pw.dispatchEvent({ type: "keydown", key: "Enter" });
    await flushMicrotasks();
    assert.equal(loginCalls, 2);
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
    assert.match(app.scopeEl.textContent, /last 24 h/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: failed sign-in after mid-flight re-render re-enables button, shows error, and accepts retry; concurrent 200 suppresses late failure (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);

  // Trigger A (tab click) & Trigger B (window.resize)
  for (const trigger of ["tab", "resize"]) {
    let authed = false;
    let loginCalls = 0;
    const firstLogin = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) {
          return authed ? makeResponse(200, { data: dash24h }) : makeResponse(401, { error: "Unauthorized" });
        }
        if (u.startsWith("api/traces")) {
          return authed ? makeResponse(200, { data: [] }) : makeResponse(401, { error: "Unauthorized" });
        }
        if (u === "auth/login") {
          loginCalls++;
          if (loginCalls === 1) return firstLogin.promise;
          authed = true;
          return makeResponse(204, undefined);
        }
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const pw1 = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw1.value = "wrong";
      pw1.dispatchEvent({ type: "input" });
      pw1.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();
      assert.equal(loginCalls, 1);

      // Re-render Sign-in while POST /auth/login is still in flight
      if (trigger === "tab") {
        walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Overview").click();
        await flushMicrotasks();
      } else {
        app.triggerResize();
        await new Promise((r) => setTimeout(r, 200));
      }

      // Newly mounted button must stay disabled while login is pending and reject duplicate Enter
      const pwMid = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const btnMid = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      assert.equal(btnMid.disabled, true, `${trigger} re-render mid-flight must keep Sign in disabled while pending`);
      pwMid.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();
      assert.equal(loginCalls, 1, `${trigger} re-render mid-flight must not allow duplicate /auth/login`);

      // Resolve first login with 401 -> visible prompt must re-enable, show error, and allow retry
      firstLogin.resolve(makeResponse(401, { error: "Invalid token" }));
      await flushMicrotasks();

      const pwAfter = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      const btnAfter = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      assert.equal(btnAfter.disabled, false, `${trigger} mid-flight failure must re-enable visible Sign in button`);
      assert.match(app.viewEl.textContent, /Invalid token/);

      pwAfter.value = "good";
      pwAfter.dispatchEvent({ type: "input" });
      pwAfter.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();
      assert.equal(loginCalls, 2, `${trigger} retry after failed mid-flight login must submit /auth/login`);
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
    } finally {
      app.cleanup();
    }
  }

  // Trigger C1 (concurrent /api/traces 401 re-renders prompt while login is pending)
  {
    let authed = false;
    let loginCalls = 0;
    const delayedTrace401 = makeDeferred();
    const firstLogin = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) {
          return authed ? makeResponse(200, { data: dash24h }) : makeResponse(401, { error: "Unauthorized" });
        }
        if (u.startsWith("api/traces")) return authed ? makeResponse(200, { data: [] }) : delayedTrace401.promise;
        if (u === "auth/login") {
          loginCalls++;
          if (loginCalls === 1) return firstLogin.promise;
          authed = true;
          return makeResponse(204, undefined);
        }
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw.value = "wrong";
      pw.dispatchEvent({ type: "input" });
      pw.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();

      // Overlapping /api/traces 401 re-renders the login prompt while POST /auth/login is pending
      delayedTrace401.resolve(makeResponse(401, { error: "Unauthorized" }));
      await flushMicrotasks();
      assert.equal(walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in").disabled, true);

      firstLogin.resolve(makeResponse(401, { error: "Bad secret" }));
      await flushMicrotasks();
      const btnAfter = walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in");
      assert.equal(btnAfter.disabled, false);
      assert.match(app.viewEl.textContent, /Bad secret/);
      btnAfter.click();
      await flushMicrotasks();
      assert.equal(loginCalls, 2);
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
    } finally {
      app.cleanup();
    }
  }

  // Trigger C2 (concurrent /api/traces 200 dismisses Sign-in before /auth/login fails -> no stale error overwrite)
  {
    const delayedTrace200 = makeDeferred();
    const firstLogin = makeDeferred();
    let dashCount = 0;
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) {
          dashCount++;
          return dashCount === 1 ? makeResponse(401, { error: "Unauthorized" }) : makeResponse(200, { data: dash24h });
        }
        if (u.startsWith("api/traces")) return delayedTrace200.promise;
        if (u === "auth/login") return firstLogin.promise;
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw.value = "wrong";
      pw.dispatchEvent({ type: "input" });
      pw.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();

      delayedTrace200.resolve(makeResponse(200, { data: [] }));
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

      firstLogin.resolve(makeResponse(401, { error: "Invalid token" }));
      await flushMicrotasks();
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));
      assert.ok(!app.viewEl.textContent.includes("Invalid token"), "late login failure after concurrent 200 must not surface stale error");
    } finally {
      app.cleanup();
    }
  }

  // Trigger C3 (concurrent /api/traces 200 dismisses Sign-in before /auth/login returns 204 -> does not abort new Ask)
  {
    const delayedTrace200 = makeDeferred();
    const firstLogin = makeDeferred();
    const askDeferred = makeDeferred();
    let dashCount = 0;
    const app = bootStandaloneApp({
      hash: "#view=traces&range=24",
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) {
          dashCount++;
          return dashCount === 1 ? makeResponse(401, { error: "Unauthorized" }) : makeResponse(200, { data: dash24h });
        }
        if (u.startsWith("api/traces")) return delayedTrace200.promise;
        if (u === "auth/login") return firstLogin.promise;
        if (u === "api/ask") return askDeferred.promise;
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw.value = "s3cret";
      pw.dispatchEvent({ type: "input" });
      pw.dispatchEvent({ type: "keydown", key: "Enter" });
      await flushMicrotasks();

      // Concurrent 200 clears Sign-in; user switches to Ask and submits a question before /auth/login returns 204
      delayedTrace200.resolve(makeResponse(200, { data: [] }));
      await flushMicrotasks();
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      askInput.value = "live question?";
      askInput.dispatchEvent({ type: "input" });
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();

      // Late /auth/login 204 settles -> must NOT abort the in-flight Ask request
      firstLogin.resolve(makeResponse(204, undefined));
      await flushMicrotasks();
      askDeferred.resolve(
        makeResponse(200, {
          data: {
            question: "live question?",
            answer: "Survives late login 204.",
            steps: [],
            sql: null,
            schema: [],
            rows: [],
            followups: [],
          },
        }),
      );
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Survives late login 204/);
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: omitting range on hashchange resets to Server default and handles 200 (6h), 503, and gated sign-in (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const dash6h = mockDashboard(new Date(end.getTime() - 6 * 3_600_000), end, "hour", null);

  // Case A: #view=overview&range=72 loaded -> hashchange to #view=traces -> resets to Server default & loads 6h default
  {
    const calls = [];
    const defaultDash = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=overview&range=72",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u === "api/dashboard?time_range_hours=72") return makeResponse(200, { data: dash72h });
        if (u === "api/dashboard?") return defaultDash.promise;
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.equal(app.rangeEl.value, "72");

      app.navigateHash("#view=traces");
      await flushMicrotasks();
      assert.equal(app.rangeEl.value, "server-default", "omitted range on hashchange must reset selector to Server default");
      assert.equal(app.rangeEl.options[0].textContent, "Server default");
      assert.deepEqual(
        calls.filter((u) => u.startsWith("api/traces")),
        ["api/traces?"],
        "traces must omit time_range_hours instead of guessing 72h or 168h",
      );

      await new Promise((r) => setTimeout(r, 320));
      assert.ok(calls.includes("api/dashboard?"), "replacement dashboard fetch must omit time_range_hours");
      assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?"]);

      defaultDash.resolve(makeResponse(200, { data: dash6h }));
      await flushMicrotasks();
      assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?"]);
      assert.equal(app.rangeEl.value, "6");
      assert.equal(app.rangeEl.options.find((o) => o.value === "6")?.textContent, "Last 6 h");

      // Navigating between views while already on the 6h server default must not trigger a redundant dashboard reload
      const dashCountBefore = calls.filter((u) => u.startsWith("api/dashboard")).length;
      app.navigateHash("#view=overview");
      await new Promise((r) => setTimeout(r, 320));
      assert.equal(calls.filter((u) => u.startsWith("api/dashboard")).length, dashCountBefore);
    } finally {
      app.cleanup();
    }
  }

  // Case B: #view=overview&range=72 loaded -> hashchange to #view=traces -> replacement api/dashboard? fails 503 -> Traces omits hours
  {
    const calls = [];
    const app = bootStandaloneApp({
      hash: "#view=overview&range=72",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u === "api/dashboard?time_range_hours=72") return makeResponse(200, { data: dash72h });
        if (u === "api/dashboard?") return makeResponse(503, { error: "Server busy" });
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      app.navigateHash("#view=traces");
      await new Promise((r) => setTimeout(r, 320));
      assert.deepEqual(
        calls.filter((u) => u.startsWith("api/traces")),
        ["api/traces?"],
        "after 503 on server-default reset, /api/traces must unblock omitting time_range_hours",
      );
      assert.equal(app.rangeEl.value, "server-default");
    } finally {
      app.cleanup();
    }
  }

  // Case C: #view=overview&range=72 loaded -> 401 opens Sign-in -> gated hashchange to #view=traces -> sign in uses server default
  {
    const calls = [];
    const postLoginDash = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=overview&range=72",
      fetchImpl: async (url) => {
        const u = String(url);
        calls.push(u);
        if (u === "api/dashboard?time_range_hours=72") return makeResponse(200, { data: dash72h });
        if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(204, undefined);
        if (u === "api/dashboard?") return postLoginDash.promise;
        if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      askInput.value = "check";
      askInput.dispatchEvent({ type: "input" });
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /Sign in/);

      const callsBefore = calls.length;
      app.navigateHash("#view=traces");
      await flushMicrotasks();
      assert.equal(calls.length, callsBefore, "gated omitted-range hashchange must not fire unauthenticated fetch");
      assert.equal(app.rangeEl.value, "server-default");

      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw.value = "s3cret";
      pw.dispatchEvent({ type: "input" });
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in").click();
      await flushMicrotasks();
      assert.ok(calls.includes("api/dashboard?"), "post-login refresh after gated omitted-range hashchange must omit time_range_hours");
      assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?"]);

      postLoginDash.resolve(makeResponse(200, { data: dash6h }));
      await flushMicrotasks();
      assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?"]);
      assert.equal(app.rangeEl.value, "6");
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: omitted-range hashchange preserves an untouched 168h preset server default without reloading (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash168h = mockDashboard(new Date(end.getTime() - 168 * 3_600_000), end, "day", null);
  const calls = [];
  const app = bootStandaloneApp({
    hash: "#view=overview",
    fetchImpl: async (url) => {
      const u = String(url);
      calls.push(u);
      if (u === "api/dashboard?") return makeResponse(200, { data: dash168h });
      if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.deepEqual(calls, ["api/dashboard?"]);
    assert.equal(app.rangeEl.value, "168");

    app.navigateHash("#view=traces");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(
      calls.filter((u) => u.startsWith("api/dashboard")).length,
      1,
      "omitted-range hashchange must not reload an untouched 168h preset server default",
    );
    assert.equal(app.rangeEl.value, "168");
    assert.deepEqual(calls.filter((u) => u.startsWith("api/traces")), ["api/traces?time_range_hours=168"]);

    // Legacy hash form (#overview) must also keep the untouched 168h server default without reloading
    app.navigateHash("#overview");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(calls.filter((u) => u.startsWith("api/dashboard")).length, 1);
    assert.equal(app.rangeEl.value, "168");
  } finally {
    app.cleanup();
  }
});

test("behavioral: 429 banner after omitted-range hashchange unblocks Traces without reopening Sign-in (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const traceRow = {
    trace_id: "trace-429-unblocked",
    start_ts: "2026-12-21T10:00:00Z",
    last_ts: "2026-12-21T10:00:01Z",
    duration_ms: 1000,
    events: 2,
    error_events: 0,
    agents: "coder",
  };
  const calls = [];
  const app = bootStandaloneApp({
    hash: "#view=overview&range=72",
    fetchImpl: async (url) => {
      const u = String(url);
      calls.push(u);
      if (u === "api/dashboard?time_range_hours=72") return makeResponse(200, { data: dash72h });
      if (u === "api/dashboard?") {
        return makeResponse(
          429,
          { error: "Too many failed authentication attempts — retry shortly." },
          { "retry-after": "30" },
        );
      }
      if (u.startsWith("api/traces")) return makeResponse(200, { data: [traceRow] });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    app.navigateHash("#view=traces");
    await new Promise((r) => setTimeout(r, 320));

    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"), "429 with loaded data must stay a banner, not reopen Sign-in");
    assert.match(app.statusEl.textContent, /retry in 30s/);
    assert.deepEqual(
      calls.filter((u) => u.startsWith("api/traces")),
      ["api/traces?"],
      "429 banner after omitted-range reset must unblock /api/traces omitting time_range_hours",
    );
    assert.ok(walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-429-unblocked"));
  } finally {
    app.cleanup();
  }
});

test("behavioral: clearServerDefaultOption runs immediately on hash preset, dropdown pick, and preset dashboard load (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);

  // Site 1: hashchange to a preset immediately clears Server default before any response arrives
  {
    const pendingDash = makeDeferred();
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async () => pendingDash.promise,
    });
    try {
      await flushMicrotasks();
      assert.ok(app.rangeEl.options.some((o) => o.value === "server-default"));
      app.navigateHash("#view=overview&range=72");
      assert.ok(!app.rangeEl.options.some((o) => o.value === "server-default"), "hashchange preset must clear Server default immediately");
      assert.equal(app.rangeEl.value, "72");
    } finally {
      app.cleanup();
    }
  }

  // Site 2: setData with a preset server default (24h) clears Server default
  {
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async () => makeResponse(200, { data: dash24h }),
    });
    try {
      await flushMicrotasks();
      assert.ok(!app.rangeEl.options.some((o) => o.value === "server-default"), "preset setData must clear Server default");
      assert.equal(app.rangeEl.value, "24");
    } finally {
      app.cleanup();
    }
  }

  // Site 3: rangeEl dropdown pick after a 503 immediately clears Server default before debounce/response
  {
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async () => makeResponse(503, { error: "Server busy" }),
    });
    try {
      await flushMicrotasks();
      assert.ok(app.rangeEl.options.some((o) => o.value === "server-default"));
      app.rangeEl.value = "72";
      app.rangeEl.dispatchEvent({ type: "change" });
      assert.ok(!app.rangeEl.options.some((o) => o.value === "server-default"), "dropdown preset pick must clear Server default immediately");
      assert.equal(app.rangeEl.value, "72");
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: Explore omits time_range_hours for Estimate, Run, and Copy widget JSON while selector shows Server default (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const widgetCalls = [];
  const widgetSpec = { v: 1, measure: "events", dimension: "agent", granularity: "hour", filters: {} };
  const app = bootStandaloneApp({
    hash: "#view=explore&range=72",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=72") return makeResponse(200, { data: dash72h });
      if (u === "api/dashboard?") return makeResponse(503, { error: "Server busy" });
      if (u.startsWith("api/widget?")) {
        widgetCalls.push(u);
        if (u.includes("dry_run=1")) {
          return makeResponse(200, {
            data: { spec: widgetSpec, rows: [], dry_run: true, estimated_bytes: 5_000_000, source: "mock" },
          });
        }
        return makeResponse(200, {
          data: { spec: widgetSpec, rows: [{ dim: "coder", value: 7 }], bytes_processed: 5_000_000, source: "mock" },
        });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "72");

    // In-tab hash navigation to #view=explore (omitted range) while replacement /api/dashboard returns 503
    app.navigateHash("#view=explore");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.rangeEl.value, "server-default", "selector must display Server default");

    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Copy widget JSON").click();
    await flushMicrotasks();
    const copied = JSON.parse(app.getClipboard());
    assert.equal("time_range_hours" in copied, false, "Copy widget JSON must omit time_range_hours while Server default is unknown");

    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Estimate scan").click();
    await flushMicrotasks();
    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Run query").click();
    await flushMicrotasks();

    assert.equal(widgetCalls.length, 2);
    for (const u of widgetCalls) {
      assert.ok(!u.includes("time_range_hours="), `Explore /api/widget must omit time_range_hours on Server default, got ${u}`);
    }
  } finally {
    app.cleanup();
  }
});

test("behavioral: Traces selects a temporary option for an unknown pending #agent= during dashboard 503 and reconciles on recovery (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24hAlpha = { ...mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", "alpha"), agentsList: ["alpha"] };
  const dash72hBeta = { ...mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", "beta"), agentsList: ["alpha", "beta"] };
  const betaRow = {
    trace_id: "trace-beta-503",
    start_ts: "2026-12-21T10:00:00Z",
    last_ts: "2026-12-21T10:00:01Z",
    duration_ms: 1000,
    events: 2,
    error_events: 0,
    agents: "beta",
  };
  let betaDashAttempts = 0;
  const app = bootStandaloneApp({
    hash: "#view=traces&range=24&agent=alpha",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24&agent=alpha") return makeResponse(200, { data: dash24hAlpha });
      if (u === "api/dashboard?time_range_hours=72&agent=beta") {
        betaDashAttempts++;
        return betaDashAttempts === 1 ? makeResponse(503, { error: "Server busy" }) : makeResponse(200, { data: dash72hBeta });
      }
      if (u === "api/dashboard?time_range_hours=720&agent=beta") return makeResponse(200, { data: dash72hBeta });
      if (u === "api/traces?time_range_hours=24&agent=alpha") return makeResponse(200, { data: [] });
      if (u.startsWith("api/traces?") && u.includes("agent=beta")) return makeResponse(200, { data: [betaRow] });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.equal(app.agentEl.value, "alpha");

    // Navigate to agent=beta (absent from prior 24h agentsList) while /api/dashboard returns 503
    app.navigateHash("#view=traces&range=72&agent=beta");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.agentEl.value, "beta", "agent selector must show beta rather than stale alpha while rendering beta rows");
    assert.ok(walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-beta-503"));
    assert.ok(app.agentEl.options.some((o) => o.value === "beta" && o.dataset.pendingAgent === "1"));

    // Dashboard recovery reconciles the temporary option with authoritative agentsList
    app.rangeEl.value = "720";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.agentEl.value, "beta");
    assert.ok(
      !app.agentEl.options.some((o) => o.dataset.pendingAgent === "1"),
      "temporary pending option must be replaced by authoritative options after setData()",
    );
  } finally {
    app.cleanup();
  }
});

test("behavioral: changing range or agent dropdown during dashboard 503 immediately syncs shared Traces hash and refetches Traces (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = { ...mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null), agentsList: ["alpha", "beta"] };
  const traceCalls = [];
  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
      if (u.startsWith("api/dashboard")) return makeResponse(503, { error: "Server busy" });
      if (u.startsWith("api/traces")) {
        traceCalls.push(u);
        return makeResponse(200, { data: [] });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.equal(app.location.hash, "#view=traces&range=24");

    // Change range dropdown to 72 while /api/dashboard returns 503
    app.rangeEl.value = "72";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.location.hash, "#view=traces&range=72", "range dropdown change during dashboard 503 must sync URL hash");
    assert.ok(traceCalls.includes("api/traces?time_range_hours=72"), "Traces must refetch for the new 72h dropdown range");

    // Change agent dropdown to beta while /api/dashboard returns 503
    app.agentEl.value = "beta";
    app.agentEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.location.hash, "#view=traces&range=72&agent=beta", "agent dropdown change during dashboard 503 must sync URL hash");
    assert.ok(traceCalls.includes("api/traces?time_range_hours=72&agent=beta"));
  } finally {
    app.cleanup();
  }
});

test("behavioral: Traces labels requested window (Server default & 168h) and scopes stale 24h dashboard header/banner on 503 (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const dash168h = mockDashboard(new Date(end.getTime() - 168 * 3_600_000), end, "day", null);
  // 96h-old trace — explicitly outside the cached 24h dashboard window
  const trace96hOld = {
    trace_id: "trace-96h-outside-24h",
    start_ts: "2026-12-17T12:00:00Z",
    last_ts: "2026-12-17T12:00:02Z",
    duration_ms: 2000,
    events: 4,
    error_events: 0,
    agents: "coder",
  };
  let allow168hRecovery = false;
  const app = bootStandaloneApp({
    hash: "#view=overview&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
      if (u === "api/dashboard?") return makeResponse(503, { error: "Server busy" });
      if (u === "api/dashboard?time_range_hours=168") {
        return allow168hRecovery
          ? makeResponse(200, { data: dash168h })
          : makeResponse(503, { error: "Server busy" });
      }
      if (u === "api/traces?" || u === "api/traces?time_range_hours=168") {
        return makeResponse(200, { data: [trace96hOld] });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.scopeEl.textContent, /last 24 h · by hour/);
    assert.ok(!app.scopeEl.textContent.includes("cached dashboard panels"));

    // 1. Navigate to #view=traces (omitted range -> Server default) while /api/dashboard? returns 503
    app.navigateHash("#view=traces");
    await new Promise((r) => setTimeout(r, 320));
    assert.ok(
      walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-96h-outside-24h"),
      "96h-old trace row must render after independent /api/traces? settles",
    );
    assert.match(
      app.viewEl.textContent,
      /Server default — recent traces/,
      "Traces card must label results with Server default when hours are unknown",
    );
    assert.match(
      app.scopeEl.textContent,
      /Traces: Server default · cached dashboard panels: last 24 h · by hour/,
      "header must label Traces as Server default and scope last 24 h to cached dashboard panels",
    );
    assert.match(
      app.statusEl.textContent,
      /cached dashboard panels show previously loaded data/,
      "stale-data banner must be scoped to cached dashboard panels",
    );

    // 2. Pick 168h (7 days) from Traces dropdown while /api/dashboard?time_range_hours=168 returns 503
    app.rangeEl.value = "168";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.ok(walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-96h-outside-24h"));
    assert.match(
      app.viewEl.textContent,
      /last 7 days — recent traces/,
      "Traces card must label results with requested last 7 days window",
    );
    assert.match(
      app.scopeEl.textContent,
      /Traces: last 7 days · cached dashboard panels: last 24 h · by hour/,
      "header must label Traces as last 7 days and scope last 24 h to cached dashboard panels",
    );
    assert.match(app.statusEl.textContent, /cached dashboard panels show previously loaded data/);

    // 3. Recovery clears the cached-panels qualifier once /api/dashboard catches up to 168h
    allow168hRecovery = true;
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.match(app.scopeEl.textContent, /last 7 days · by day/);
    assert.ok(!app.scopeEl.textContent.includes("cached dashboard panels"));
    assert.equal(app.statusEl.textContent, "");
  } finally {
    app.cleanup();
  }
});

test("behavioral: rapid Traces dropdown changes abort superseded /api/traces requests and settle on the final scope (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = { ...mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null), agentsList: ["alpha", "beta"] };
  const traceCalls = [];
  const abortedUrls = [];
  const finalRow = {
    trace_id: "trace-final-168-beta",
    start_ts: "2026-12-21T10:00:00Z",
    last_ts: "2026-12-21T10:00:01Z",
    duration_ms: 1000,
    events: 2,
    error_events: 0,
    agents: "beta",
  };
  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
      if (u.startsWith("api/dashboard")) return makeResponse(503, { error: "Server busy" });
      if (u.startsWith("api/traces")) {
        traceCalls.push(u);
        if (u === "api/traces?time_range_hours=24") return makeResponse(200, { data: [] });
        if (u === "api/traces?time_range_hours=168&agent=beta") return makeResponse(200, { data: [finalRow] });
        opts?.signal?.addEventListener("abort", () => abortedUrls.push(u), { once: true });
        return new Promise(() => {});
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.deepEqual(traceCalls, ["api/traces?time_range_hours=24"]);

    app.rangeEl.value = "72";
    app.rangeEl.dispatchEvent({ type: "change" });
    app.rangeEl.value = "168";
    app.rangeEl.dispatchEvent({ type: "change" });
    app.agentEl.value = "alpha";
    app.agentEl.dispatchEvent({ type: "change" });
    app.agentEl.value = "beta";
    app.agentEl.dispatchEvent({ type: "change" });
    await flushMicrotasks();
    assert.equal(app.location.hash, "#view=traces&range=168&agent=beta");
    assert.deepEqual(
      abortedUrls,
      [
        "api/traces?time_range_hours=72",
        "api/traces?time_range_hours=168",
        "api/traces?time_range_hours=168&agent=alpha",
      ],
      "superseded intermediate /api/traces requests must be aborted",
    );
    assert.ok(
      walk(app.viewEl).some((n) => n.tagName === "button" && n.title === "trace-final-168-beta"),
      "final scope trace rows must render cleanly",
    );
  } finally {
    app.cleanup();
  }
});

test("behavioral: concurrent empty-note 401 preserves active Retry-After notice and auto-recovery clears loginDraft (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const throttleBody = { error: "Too many failed authentication attempts — retry shortly." };
  const tracesLate401 = makeDeferred();
  const dashLate200 = makeDeferred();
  let dashCalls = 0;
  let tracesCalls = 0;

  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCalls++;
        if (dashCalls === 1) return makeResponse(429, throttleBody, { "retry-after": "45" });
        if (dashCalls === 2) return dashLate200.promise;
        return makeResponse(401, { error: "Unauthorized" });
      }
      if (u.startsWith("api/traces")) {
        tracesCalls++;
        if (tracesCalls === 1) return tracesLate401.promise;
        return makeResponse(200, { data: [] });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /retry in 45s/, "initial 429 must display Retry-After guidance");

    // User types a half-entered token draft while Sign-in is open
    const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    pw.value = "half-typed-secret";
    pw.dispatchEvent({ type: "input" });

    // A concurrent /api/traces 401 (with empty guidance note) must NOT wipe the active Retry-After notice
    tracesLate401.resolve(makeResponse(401, { error: "Unauthorized" }));
    await flushMicrotasks();
    assert.match(
      app.viewEl.textContent,
      /retry in 45s/,
      "late empty-note 401 must preserve active Retry-After throttle guidance",
    );

    // Trigger an automatic recovery via dashboard 200 (without submitting the form) -> must clear loginDraft
    app.rangeEl.value = "72";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    dashLate200.resolve(makeResponse(200, { data: dash24h }));
    await flushMicrotasks();
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

    // Later 401 reopens Sign-in -> input must NOT resurrect the stale half-typed-secret draft
    app.rangeEl.value = "168";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    const pwReopened = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    assert.ok(pwReopened, "later 401 must reopen Sign-in");
    assert.equal(pwReopened.value, "", "automatic Sign-in dismissal must clear saved loginDraft");
  } finally {
    app.cleanup();
  }
});

test("behavioral: successful login after concurrent Traces 200 advances authEpoch so pre-cookie dashboard 401 retries without reopening Sign-in (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const slowTraces200 = makeDeferred();
  const loginDeferred = makeDeferred();
  const preCookieDash401 = makeDeferred();
  const askDeferred = makeDeferred();
  let dash72Calls = 0;

  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
      if (u === "api/traces?time_range_hours=24") return makeResponse(200, { data: [] });
      if (u === "api/dashboard?time_range_hours=72") {
        dash72Calls++;
        if (dash72Calls === 1) return makeResponse(401, { error: "Unauthorized" });
        if (dash72Calls === 2) return preCookieDash401.promise;
        return makeResponse(200, { data: dash72h });
      }
      if (u === "api/traces?time_range_hours=72") return slowTraces200.promise;
      if (u === "auth/login") return loginDeferred.promise;
      if (u === "api/ask") return askDeferred.promise;
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();

    // Navigate to 72h: dashboard returns 401 (opens Sign-in at epoch 0) while slow Traces stays in flight
    app.navigateHash("#view=traces&range=72");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(dash72Calls, 1);
    assert.match(app.viewEl.textContent, /this dashboard requires an access token/);

    // User submits valid token (POST /auth/login stays in flight)
    const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
    pw.value = "valid-token";
    pw.dispatchEvent({ type: "input" });
    pw.dispatchEvent({ type: "keydown", key: "Enter" });
    await flushMicrotasks();

    // Slow Traces 200 arrives first: closes Sign-in (epoch 0 -> 1) and triggers pre-cookie refresh #2 at epoch 1
    slowTraces200.resolve(makeResponse(200, { data: [] }));
    await flushMicrotasks();
    assert.equal(dash72Calls, 2);
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

    // User also starts an Ask query after Sign-in closed (must NOT be disturbed by login 204)
    walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
    await flushMicrotasks();
    const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
    askInput.value = "top errors?";
    askInput.dispatchEvent({ type: "input" });
    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Analyzing…/);

    // Login 204 lands: prompt is already closed, so it must advance authEpoch (1 -> 2) without aborting Ask
    loginDeferred.resolve(makeResponse(204, null));
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Analyzing…/, "late login 204 must not abort in-flight Ask when prompt already closed");

    // Pre-cookie refresh #2 (reqEpoch 1) now returns 401 -> must be treated as stale and retry (#3 -> 200), NOT reopen Sign-in
    preCookieDash401.resolve(makeResponse(401, { error: "Unauthorized" }));
    await flushMicrotasks();
    assert.equal(dash72Calls, 3, "stale pre-cookie dashboard 401 must retry with the new session cookie");
    assert.ok(
      !app.viewEl.textContent.includes("this dashboard requires an access token"),
      "newly signed-in user must NOT be sent back to Sign-in by a pre-cookie dashboard 401",
    );
    assert.match(app.scopeEl.textContent, /last 3 days/);

    // In-flight Ask completes undisturbed
    askDeferred.resolve(
      makeResponse(200, {
        data: { question: "top errors?", answer: "None", steps: [], sql: null, schema: [], rows: [], followups: [] },
      }),
    );
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /None/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: delayed Traces 401 after cached-dashboard 429 banner preserves unexpired Retry-After deadline on Sign-in (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const throttleBody = { error: "Too many failed authentication attempts — retry shortly." };
  const delayedTraces401 = makeDeferred();

  const app = bootStandaloneApp({
    hash: "#view=traces&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
      if (u === "api/traces?time_range_hours=24") return makeResponse(200, { data: [] });
      if (u === "api/dashboard?time_range_hours=72") return makeResponse(429, throttleBody, { "retry-after": "45" });
      if (u === "api/traces?time_range_hours=72") return delayedTraces401.promise;
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    app.navigateHash("#view=traces&range=72");
    await new Promise((r) => setTimeout(r, 320));
    assert.match(app.statusEl.textContent, /retry in 45s/, "cached dashboard 429 must paint Retry-After banner");
    assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

    // Delayed Traces 401 opens Sign-in and clears statusEl -> Sign-in must carry over the remaining Retry-After guidance
    delayedTraces401.resolve(makeResponse(401, { error: "Unauthorized" }));
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /this dashboard requires an access token/);
    assert.equal(app.statusEl.textContent, "");
    assert.match(
      app.viewEl.textContent,
      /retry in 4[0-5]s/,
      "Sign-in opened after a 429 banner must preserve the unexpired Retry-After deadline",
    );
  } finally {
    app.cleanup();
  }
});

test("behavioral: explicit empty #range= on hashchange keeps current window like other invalid explicit values (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
  const dashCalls = [];

  const app = bootStandaloneApp({
    hash: "#view=overview&range=72",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCalls.push(u);
        return makeResponse(200, { data: dash72h });
      }
      if (u.startsWith("api/traces")) return makeResponse(200, { data: [] });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "72");
    assert.equal(dashCalls.length, 1);

    // Explicit empty #range= must keep 72h (not reset to Server default)
    app.navigateHash("#view=traces&range=");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.rangeEl.value, "72", "explicit empty #range= must keep the current window");
    assert.equal(dashCalls.length, 1, "explicit empty #range= must not trigger a server-default reload");

    // Truly omitted range still resets a user-picked range to Server default
    app.navigateHash("#view=traces");
    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "server-default", "omitted range must still reset a user-picked range to Server default");
  } finally {
    app.cleanup();
  }
});

test("resolveAuthPromptNote recomputes Retry-After from deadline and drops expired throttle text (#636)", () => {
  const t0 = 1_700_000_000_000;
  const throttleMsg = "Too many failed authentication attempts — retry shortly.";
  const state = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(state, 429, throttleMsg, "45", false, undefined, 0, t0);
  assert.equal(state.authRequired, true);
  assert.equal(state.authPromptNote, "Too many failed authentication attempts — retry in 45s.");
  assert.equal(activeAuthThrottleNote(state, t0 + 25_000), "Too many failed authentication attempts — retry in 20s.");
  assert.equal(resolveAuthPromptNote(state, t0 + 25_000), "Too many failed authentication attempts — retry in 20s.");

  // Concurrent 401 while throttle is still active updates countdown instead of freezing at 45s.
  applyStandaloneDashboardFailure(state, 401, "Unauthorized", null, false, undefined, 0, t0 + 25_000);
  assert.equal(state.authPromptNote, "Too many failed authentication attempts — retry in 20s.");

  // Once the deadline expires, both resolveAuthPromptNote and a later 401 drop the stale countdown.
  assert.equal(resolveAuthPromptNote(state, t0 + 46_000), "");
  assert.equal(state.authPromptNote, "");

  // Re-record throttle and verify a later 401 after expiry clears it directly inside applyStandaloneDashboardFailure.
  recordAuthThrottle(state, throttleMsg, "10", t0);
  state.authPromptNote = "Too many failed authentication attempts — retry in 10s.";
  applyStandaloneDashboardFailure(state, 401, "Unauthorized", null, false, undefined, 0, t0 + 11_000);
  assert.equal(state.authPromptNote, "", "later 401 after throttle expiry must not preserve expired retry countdown");

  // Non-throttle errors (e.g. Invalid token) remain preserved.
  state.authPromptNote = "Invalid token — try again.";
  assert.equal(resolveAuthPromptNote(state, t0 + 12_000), "Invalid token — try again.");

  // Expired banner deadline (empty authPromptNote) must be cleared so a later untimed 429 login note is not wiped.
  const bannerState = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 1,
  };
  const b1 = applyStandaloneDashboardFailure(bannerState, 429, "Too many failed authentication attempts.", "10", true, undefined, 1, 1000);
  assert.equal(b1.action, "banner");
  assert.equal(bannerState.authPromptNote, "");
  assert.equal(bannerState.authThrottleUntilMs, 11_000);

  const b2 = applyStandaloneDashboardFailure(bannerState, 429, "Too many failed authentication attempts.", null, false, undefined, 1, 20_000);
  assert.equal(b2.action, "login");
  assert.equal(bannerState.authThrottleUntilMs, 0, "untimed 429 after expiry must clear expired deadline");
  assert.equal(bannerState.authPromptNote, "Too many failed authentication attempts. Retry shortly.");
  assert.equal(
    resolveAuthPromptNote(bannerState, 20_000),
    "Too many failed authentication attempts. Retry shortly.",
    "rendering Sign-in must not wipe a new untimed 429 notice because of a prior expired banner deadline",
  );

  // resolveAuthPromptNote also clears an expired deadline directly when authPromptNote is empty.
  recordAuthThrottle(bannerState, throttleMsg, "5", 30_000);
  bannerState.authPromptNote = "";
  assert.equal(resolveAuthPromptNote(bannerState, 40_000), "");
  assert.equal(bannerState.authThrottleUntilMs, 0);

  // Authoritative dashboard data clears an unexpired throttle deadline so a subsequent 401 does not resurrect it.
  const clearState = {
    authRequired: false,
    authPromptNote: "",
    pendingAgent: undefined,
    authEpoch: 0,
  };
  applyStandaloneDashboardFailure(clearState, 429, throttleMsg, "45", true, undefined, 0, t0);
  assert.equal(activeAuthThrottleNote(clearState, t0 + 1000), "Too many failed authentication attempts — retry in 44s.");
  applyAuthoritativeDashboardData(clearState);
  assert.equal(clearState.authThrottleUntilMs, 0);
  assert.equal(activeAuthThrottleNote(clearState, t0 + 1000), "");
  applyStandaloneDashboardFailure(clearState, 401, "Unauthorized", null, true, undefined, clearState.authEpoch, t0 + 2000);
  assert.equal(clearState.authPromptNote, "", "post-recovery 401 must not resurrect a throttle cleared by authoritative dashboard data");
});

test("behavioral: view-only hash navigation after Explore Estimate/Run learns BQAA_DEFAULT_HOURS=6 keeps Explore result and in-flight Ask (#636)", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const start6h = new Date(end.getTime() - 6 * 3_600_000);
  const window6h = { start: start6h.toISOString(), end: end.toISOString() };
  const widgetSpec = { v: 1, measure: "events", dimension: "agent", granularity: "hour", filters: {} };
  const dashCalls = [];
  const traceCalls = [];
  const askDeferred = makeDeferred();

  const app = bootStandaloneApp({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCalls.push(u);
        return makeResponse(503, { error: "temporarily unavailable" });
      }
      if (u.startsWith("api/widget?") && u.includes("dry_run=1")) {
        return makeResponse(200, {
          data: { spec: widgetSpec, window: window6h, rows: [], dry_run: true, estimated_bytes: 4_200_000, source: "mock" },
        });
      }
      if (u.startsWith("api/widget?")) {
        return makeResponse(200, {
          data: { spec: widgetSpec, window: window6h, rows: [{ dim: "alpha-6h", value: 9 }], bytes_processed: 4_200_000, source: "mock" },
        });
      }
      if (u.startsWith("api/traces")) {
        traceCalls.push(u);
        return makeResponse(200, { data: [] });
      }
      if (u === "api/ask") return askDeferred.promise;
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.deepEqual(dashCalls, ["api/dashboard?"]);
    assert.equal(app.rangeEl.value, "server-default");

    // Estimate and Run learn BQAA_DEFAULT_HOURS=6 from the server response (not an explicit user range pick).
    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Estimate scan").click();
    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "6");

    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Run query").click();
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /alpha-6h/);

    // Switch to Ask and start an in-flight question.
    app.navigateHash("#view=ask");
    await flushMicrotasks();
    const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
    askInput.value = "top errors?";
    askInput.dispatchEvent({ type: "input" });
    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Analyzing…/);

    // Follow view-only hash links (#view=traces -> #view=explore -> #view=ask) while Ask is in flight.
    app.navigateHash("#view=traces");
    await new Promise((r) => setTimeout(r, 320));
    assert.deepEqual(dashCalls, ["api/dashboard?"], "view-only hash navigation after server-learned window must not refetch dashboard");
    assert.deepEqual(traceCalls, ["api/traces?time_range_hours=6"], "Traces must keep the learned 6h window");

    app.navigateHash("#view=explore");
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /alpha-6h/, "view-only hash navigation must not discard Explore results");

    app.navigateHash("#view=ask");
    await flushMicrotasks();
    assert.ok(!app.viewEl.textContent.includes("Analysis cancelled"), "view-only hash navigation must not cancel an in-flight Ask");
    askDeferred.resolve(
      makeResponse(200, {
        data: { question: "top errors?", answer: "No failures in 6h.", steps: [], sql: null, schema: [], rows: [], followups: [] },
      }),
    );
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /No failures in 6h/);

    // Switching agent after a server-learned window (without explicit range pick) keeps omitting time_range_hours on /api/dashboard.
    app.navigateHash("#view=explore&agent=coder");
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(
      dashCalls.at(-1),
      "api/dashboard?agent=coder",
      "switching agent after a server-learned window must omit time_range_hours on /api/dashboard",
    );

    // Contrast: an explicit user range pick followed by an omitted-range hash STILL resets to Server default.
    app.rangeEl.value = "72";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((r) => setTimeout(r, 320));
    assert.equal(app.rangeEl.value, "72");
    app.navigateHash("#view=traces");
    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "server-default", "explicit user range choice must still reset on omitted-range hash navigation");
  } finally {
    app.cleanup();
  }
});

test("behavioral: expired Retry-After throttle guidance drops on re-render and later 401; dashboard 401 clears stale Traces header (#636)", async () => {
  let now = 1_700_000_000_000;
  const throttleBody = { error: "Too many failed authentication attempts — retry shortly." };
  let dashCount = 0;
  const tracesLate401 = makeDeferred();

  const app = bootStandaloneApp({
    hash: "#view=traces",
    getNow: () => now,
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard")) {
        dashCount++;
        if (dashCount === 1) return makeResponse(429, throttleBody, { "retry-after": "30" });
        return makeResponse(401, { error: "Unauthorized" });
      }
      if (u.startsWith("api/traces")) return tracesLate401.promise;
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /retry in 30s/);
    assert.ok(
      !app.scopeEl.textContent.includes("Traces:"),
      "opening Sign-in from dashboard auth failure must clear stale Traces scope header",
    );

    // 10s later: re-render recomputes remaining countdown (20s).
    now += 10_000;
    app.triggerResize();
    await new Promise((r) => setTimeout(r, 200));
    assert.match(app.viewEl.textContent, /retry in 20s/);

    // 25s later (past 30s deadline): re-render drops stale countdown guidance completely.
    now += 25_000;
    app.triggerResize();
    await new Promise((r) => setTimeout(r, 200));
    assert.ok(!app.viewEl.textContent.includes("retry in"), "expired Retry-After text must not stay frozen after deadline");

    // A later 401 after expiry must also leave the prompt note clean (no resurrected countdown).
    tracesLate401.resolve(makeResponse(401, { error: "Unauthorized" }));
    await flushMicrotasks();
    assert.ok(!app.viewEl.textContent.includes("retry in"), "later 401 after throttle expiry must not resurrect expired countdown");
    assert.ok(!app.scopeEl.textContent.includes("Traces:"));
  } finally {
    app.cleanup();
  }
});

test("behavioral: login 429 and secondary Ask/Traces 429 record throttle deadlines that recompute, expire, and clear on recovery (#636)", async () => {
  const throttleBody = { error: "Too many failed authentication attempts — retry shortly." };

  // Part A: POST /auth/login 429 records deadline so resize recomputes remaining seconds and drops on expiry.
  {
    let now = 1_700_000_000_000;
    const app = bootStandaloneApp({
      hash: "#view=overview&range=24",
      getNow: () => now,
      fetchImpl: async (url) => {
        const u = String(url);
        if (u.startsWith("api/dashboard")) return makeResponse(401, { error: "Unauthorized" });
        if (u === "auth/login") return makeResponse(429, throttleBody, { "retry-after": "30" });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
      pw.value = "bad";
      pw.dispatchEvent({ type: "input" });
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Sign in").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /retry in 30s/);

      now += 10_000;
      app.triggerResize();
      await new Promise((r) => setTimeout(r, 200));
      assert.match(app.viewEl.textContent, /retry in 20s/, "login 429 must record throttle deadline so re-render recomputes countdown");

      now += 25_000;
      app.triggerResize();
      await new Promise((r) => setTimeout(r, 200));
      assert.ok(!app.viewEl.textContent.includes("retry in"), "expired login 429 countdown must drop on re-render");
    } finally {
      app.cleanup();
    }
  }

  // Part B: Secondary Ask 429 records deadline for a subsequent 401; authoritative dashboard 200 clears unexpired deadline.
  {
    let now = 1_700_000_000_000;
    const end = new Date("2026-12-21T12:00:00Z");
    const dash24h = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
    const dash72h = mockDashboard(new Date(end.getTime() - 72 * 3_600_000), end, "hour", null);
    let tracesCalls = 0;
    let dash72Calls = 0;

    const app = bootStandaloneApp({
      hash: "#view=ask&range=24",
      getNow: () => now,
      fetchImpl: async (url) => {
        const u = String(url);
        if (u === "api/dashboard?time_range_hours=24") return makeResponse(200, { data: dash24h });
        if (u === "api/ask") return makeResponse(429, throttleBody, { "retry-after": "40" });
        if (u === "api/traces?time_range_hours=24") {
          tracesCalls++;
          return makeResponse(401, { error: "Unauthorized" });
        }
        if (u === "api/dashboard?time_range_hours=72") {
          dash72Calls++;
          return dash72Calls === 1 ? makeResponse(200, { data: dash72h }) : makeResponse(401, { error: "Unauthorized" });
        }
        if (u === "api/traces?time_range_hours=72") return makeResponse(200, { data: [] });
        throw new Error(`unexpected fetch: ${u}`);
      },
    });
    try {
      await flushMicrotasks();
      const askInput = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      askInput.value = "errors?";
      askInput.dispatchEvent({ type: "input" });
      walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
      await flushMicrotasks();
      assert.match(app.viewEl.textContent, /retry in 40s/);

      // 10s later, secondary Traces 401 opens Sign-in and carries the remaining 30s deadline recorded from Ask 429.
      now += 10_000;
      walk(app.tabsEl).find((n) => n.tagName === "button" && n.textContent === "Traces").click();
      await flushMicrotasks();
      assert.equal(tracesCalls, 1);
      assert.match(app.viewEl.textContent, /this dashboard requires an access token/);
      assert.match(app.viewEl.textContent, /retry in 30s/, "Sign-in must carry unexpired Retry-After deadline recorded by secondary Ask 429");

      // Authoritative dashboard 200 clears the unexpired deadline; a 401 1s later must NOT resurrect retry in 29s.
      app.rangeEl.value = "72";
      app.rangeEl.dispatchEvent({ type: "change" });
      await new Promise((r) => setTimeout(r, 320));
      assert.ok(!app.viewEl.textContent.includes("this dashboard requires an access token"));

      now += 1_000;
      app.rangeEl.dispatchEvent({ type: "change" });
      await new Promise((r) => setTimeout(r, 320));
      assert.match(app.viewEl.textContent, /this dashboard requires an access token/);
      assert.ok(!app.viewEl.textContent.includes("retry in"), "authoritative dashboard 200 must clear unexpired throttle deadline");
    } finally {
      app.cleanup();
    }
  }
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

test("behavioral: first server-default dashboard with an invalid window is labelled unknown, not Server default", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  for (const [meta, hasUpdated] of [
    [{ start: "invalid start", end: "invalid end" }, false],
    [{ start: valid.meta.end, end: valid.meta.end }, true],
    [{ start: valid.meta.end, end: valid.meta.start }, true],
  ]) {
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async (url) => {
        if (String(url) === "api/dashboard?") {
          return makeResponse(200, { data: { ...valid, meta: { ...valid.meta, ...meta } } });
        }
        throw new Error(`unexpected fetch: ${url}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.equal(app.rangeEl.value, "server-default");
      assert.match(app.scopeEl.textContent, /dashboard panels: unknown window · by hour/);
      assert.doesNotMatch(app.scopeEl.textContent, /cached|Server default/);
      assert.match(app.footEl.textContent, /events in window/);
      assert.doesNotMatch(app.footEl.textContent, /Invalid Date/);
      assert.equal(app.footEl.textContent.includes("updated "), hasUpdated);
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: footer omits the update time when the dashboard end is not a string", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  // Date.parse(2027) is 1 January 2027, 24 hours after this start
  const start = "2026-12-31T00:00:00Z";
  for (const metaEnd of [null, 0, 2027, undefined]) {
    const app = bootStandaloneApp({
      hash: "#view=overview",
      fetchImpl: async (url) => {
        if (String(url) === "api/dashboard?") {
          return makeResponse(200, { data: { ...valid, meta: { ...valid.meta, start, end: metaEnd } } });
        }
        throw new Error(`unexpected fetch: ${url}`);
      },
    });
    try {
      await flushMicrotasks();
      assert.match(app.scopeEl.textContent, /dashboard panels: unknown window · by hour/);
      assert.match(app.footEl.textContent, /events in window/);
      assert.doesNotMatch(app.footEl.textContent, /updated /, `meta.end ${metaEnd} is not a timestamp`);
    } finally {
      app.cleanup();
    }
  }
});

test("behavioral: a failed refresh labels invalid-window panels cached, in Traces too, until data loads", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  let respond = () =>
    makeResponse(200, { data: { ...valid, meta: { ...valid.meta, end: "invalid end" } } });
  const app = bootStandaloneApp({
    hash: "#view=traces&range=168",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard?")) return respond();
      if (u.startsWith("api/traces?")) return makeResponse(200, { data: [] });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  const refresh = async () => {
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((resolve) => setTimeout(resolve, 320));
  };
  try {
    await flushMicrotasks();
    const unknown = /Traces: last 7 days · dashboard panels: unknown window · by hour/;
    assert.match(app.scopeEl.textContent, unknown);

    const invalid = respond;
    respond = () => makeResponse(503, { error: "unavailable" });
    await refresh();
    assert.match(app.statusEl.textContent, /cached dashboard panels show previously loaded data/);
    assert.match(
      app.scopeEl.textContent,
      /Traces: last 7 days · cached dashboard panels: unknown window · by hour/,
    );

    respond = invalid;
    await refresh();
    assert.match(app.scopeEl.textContent, unknown);

    // Sign-in replaces the panels, so nothing cached is left on screen.
    respond = () => makeResponse(503, { error: "unavailable" });
    await refresh();
    assert.match(app.scopeEl.textContent, /cached dashboard panels/);
    respond = () => makeResponse(401, { error: "unauthorized" });
    await refresh();
    assert.match(app.viewEl.textContent, /Sign in/);
    assert.doesNotMatch(app.scopeEl.textContent, /cached/);

    // Another failure while sign-in stays open must not call anything cached.
    app.rangeEl.value = "72";
    for (const [status, error, message] of [
      [503, "unavailable", /Load failed: unavailable/],
      [429, "Too many failed authentication attempts", /Too many failed authentication attempts/],
    ]) {
      respond = () => makeResponse(status, { error });
      await refresh();
      assert.match(app.viewEl.textContent, /Sign in/);
      assert.match(`${app.statusEl.textContent} ${app.viewEl.textContent}`, message);
      for (const node of [app.scopeEl, app.statusEl, app.viewEl]) {
        assert.doesNotMatch(node.textContent, /cached/i);
      }
    }
  } finally {
    app.cleanup();
  }
});

test("behavioral: sign-in screen does not label a valid earlier window cached", async () => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  let respond = () => makeResponse(200, { data: valid });
  const app = bootStandaloneApp({
    hash: "#view=overview",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard?")) return respond();
      throw new Error(`unexpected fetch: ${url}`);
    },
  });
  try {
    await flushMicrotasks();
    assert.match(app.scopeEl.textContent, /last 24 h · by hour/);

    respond = () => makeResponse(401, { error: "unauthorized" });
    app.rangeEl.value = "168";
    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((resolve) => setTimeout(resolve, 320));
    assert.match(app.viewEl.textContent, /Sign in/);
    assert.match(app.scopeEl.textContent, /dashboard panels: last 24 h · by hour/);
    assert.doesNotMatch(app.scopeEl.textContent, /cached/);
  } finally {
    app.cleanup();
  }
});

test("behavioral: numeric dashboard starts leave the window unknown and keep the footer update time", async (t) => {
  for (const [start, end] of [[2026, "2026-01-02T00:00:00Z"], [0, "2000-01-03T00:00:00Z"]]) {
    const valid = mockDashboard(new Date(Date.parse(end) - 24 * 3_600_000), new Date(end), "hour", null);
    const app = bootStandaloneApp({
      fetchImpl: async () => makeResponse(200, { data: { ...valid, meta: { ...valid.meta, start } } }),
    });
    t.after(app.cleanup);

    await flushMicrotasks();
    assert.equal(app.rangeEl.value, "server-default");
    assert.match(app.scopeEl.textContent, /dashboard panels: unknown window · by hour/, `meta.start ${start}`);
    assert.doesNotMatch(app.scopeEl.textContent, /cached/);
    assert.match(app.footEl.textContent, /updated /);
  }
});

test("behavioral: a valid dashboard window is labelled cached while a different window is loading", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const pending = makeDeferred();
  const app = bootStandaloneApp({
    hash: "#range=24",
    fetchImpl: async (url) => String(url) === "api/dashboard?time_range_hours=24"
      ? makeResponse(200, { data: valid })
      : pending.promise,
  });
  t.after(app.cleanup);

  await flushMicrotasks();
  app.navigateHash("#view=overview&range=72");
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.equal(app.statusEl.textContent, "Refreshing…");
  assert.match(app.scopeEl.textContent, /cached dashboard panels: last 24 h · by hour/);
});

test("behavioral: a throttled refresh leaves invalid-window panels visible and labelled cached", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const invalid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  invalid.meta.start = "invalid start";
  let respond = () => makeResponse(200, { data: invalid });
  const app = bootStandaloneApp({ hash: "#range=24", fetchImpl: async () => respond() });
  t.after(app.cleanup);

  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /dashboard panels: unknown window/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  respond = () => makeResponse(429, { error: "Too many failed authentication attempts" }, { "retry-after": "30" });
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.match(app.statusEl.textContent, /retry in \d+s/i);
  assert.match(app.scopeEl.textContent, /cached dashboard panels: unknown window/);
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  assert.equal(app.pulseWrapEl.hidden, false);
});

test("behavioral: a same-scope standalone refresh labels panels cached until data loads", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", "coder");
  const ok = makeResponse(200, { data: valid });
  let dashboardResponse = ok;
  const app = bootStandaloneApp({
    hash: "#range=24&agent=coder",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/traces?")) return makeResponse(200, { data: [] });
      assert.equal(String(url), "api/dashboard?time_range_hours=24&agent=coder");
      return dashboardResponse;
    },
  });
  t.after(app.cleanup);

  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /last 24 h · by hour/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  dashboardResponse = makeResponse(503, { error: "unavailable" });
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.match(app.statusEl.textContent, /cached dashboard panels show previously loaded data/);
  assert.match(app.scopeEl.textContent, /cached dashboard panels: last 24 h/);
  app.navigateHash("#view=traces&range=24&agent=coder");
  assert.match(
    app.scopeEl.textContent,
    /Traces: last 24 h \(coder\) · cached dashboard panels: last 24 h \(coder\) · by hour/,
  );
  app.navigateHash("#view=overview&range=24&agent=coder");

  dashboardResponse = makeResponse(401, { error: "Unauthorized" });
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.match(app.viewEl.textContent, /Sign in/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  dashboardResponse = ok;
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  assert.match(app.scopeEl.textContent, /last 24 h · by hour/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);
  assert.equal(app.statusEl.textContent, "");
});

test("behavioral: signing in labels invalid-window panels cached while the dashboard reloads", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const pending = makeDeferred();
  let respond = () => makeResponse(200, { data: { ...valid, meta: { ...valid.meta, start: 0 } } });
  const app = bootStandaloneApp({
    hash: "#range=24",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard?")) return respond();
      if (String(url) === "auth/login") return makeResponse(204);
      throw new Error(`unexpected fetch: ${url}`);
    },
  });
  t.after(app.cleanup);

  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /dashboard panels: unknown window/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  respond = () => makeResponse(401, { error: "Unauthorized" });
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.match(app.viewEl.textContent, /Sign in/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  respond = () => pending.promise;
  const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
  pw.value = "valid-token";
  pw.dispatchEvent({ type: "keydown", key: "Enter" });
  await flushMicrotasks();
  assert.equal(app.statusEl.textContent, "Refreshing…");
  assert.match(app.scopeEl.textContent, /cached dashboard panels: unknown window/);
  assert.equal(app.pulseWrapEl.hidden, false);
  assert.equal(app.footerEl.style.display, "");

  pending.resolve(makeResponse(200, { data: valid }));
  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /last 24 h · by hour/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);
});

for (const [view, button, endpoint] of [["explore", "Run query", "api/widget?"], ["ask", "Ask", "api/ask"]]) {
  test(`behavioral: ${button} sign-in hides the pulse and footer through resize and restores them on dashboard 200`, async (t) => {
    const end = new Date("2026-12-21T12:00:00Z");
    const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
    const app = bootStandaloneApp({
      hash: `#view=${view}&range=24`,
      fetchImpl: async (url) => {
        if (String(url).startsWith("api/dashboard?")) return makeResponse(200, { data: valid });
        if (String(url).startsWith(endpoint)) return makeResponse(401, { error: "Unauthorized" });
        throw new Error(`unexpected fetch: ${url}`);
      },
    });
    t.after(app.cleanup);

    await flushMicrotasks();
    assert.equal(app.pulseWrapEl.hidden, false);
    assert.notEqual(app.footerEl.style.display, "none");

    if (view === "ask") {
      const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
      input.value = "top errors?";
      input.dispatchEvent({ type: "input" });
    }
    walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === button).click();
    await flushMicrotasks();
    assert.match(app.viewEl.textContent, /Sign in/);
    assert.equal(app.pulseWrapEl.hidden, true);
    assert.equal(app.footerEl.style.display, "none");

    app.triggerResize();
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.match(app.viewEl.textContent, /Sign in/);
    assert.equal(app.pulseWrapEl.hidden, true);
    assert.equal(app.footerEl.style.display, "none");

    app.rangeEl.dispatchEvent({ type: "change" });
    await new Promise((resolve) => setTimeout(resolve, 320));
    assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
    assert.equal(app.pulseWrapEl.hidden, false);
    assert.equal(app.footerEl.style.display, "");
  });
}

test("behavioral: a dashboard 401 hides the open pulse tooltip", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const pending = makeDeferred();
  let respond = () => makeResponse(200, { data: valid });
  const app = bootStandaloneApp({ hash: "#range=24", fetchImpl: async () => respond() });
  t.after(app.cleanup);

  await flushMicrotasks();
  respond = () => pending.promise;
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.equal(app.statusEl.textContent, "Refreshing…");
  const overlay = app.pulseEl.querySelector('rect[fill="transparent"]');
  overlay.dispatchEvent({ type: "pointermove", clientX: 20, clientY: 20 });
  assert.equal(app.tooltipEl.hidden, false);
  assert.match(app.tooltipEl.textContent, /events/);

  pending.resolve(makeResponse(401, { error: "Unauthorized" }));
  await flushMicrotasks();
  assert.match(app.viewEl.textContent, /Sign in/);
  assert.equal(app.tooltipEl.hidden, true);
});

test("behavioral: an Explore 401 hides the open result chart tooltip", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const pending = makeDeferred();
  let widgetCalls = 0;
  const app = bootStandaloneApp({
    hash: "#view=explore&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard?")) return makeResponse(200, { data: valid });
      if (u.startsWith("api/widget?")) {
        if (++widgetCalls > 1) return pending.promise;
        return makeResponse(200, {
          data: {
            spec: { v: 1, measure: "events", dimension: "agent" },
            rows: [{ dim: "explore-agent", value: 42 }],
            source: "mock",
          },
        });
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  t.after(app.cleanup);

  const runQuery = () => walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Run query").click();
  await flushMicrotasks();
  runQuery();
  await flushMicrotasks();
  runQuery();
  await flushMicrotasks();
  assert.equal(widgetCalls, 2);
  assert.match(app.viewEl.textContent, /Running…/);
  const row = app.viewEl.querySelector(".hbar-row");
  assert.ok(row);
  row.dispatchEvent({ type: "pointermove", clientX: 20, clientY: 20 });
  assert.equal(app.tooltipEl.hidden, false);
  assert.match(app.tooltipEl.textContent, /explore-agent/);

  pending.resolve(makeResponse(401, { error: "Unauthorized" }));
  await flushMicrotasks();
  assert.match(app.viewEl.textContent, /Sign in/);
  assert.equal(app.tooltipEl.hidden, true);
});

test("behavioral: signing in after Ask returns 401 labels invalid-window panels cached while reloading", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const invalid = { ...valid, meta: { ...valid.meta, start: "invalid start" } };
  const reload = makeDeferred();
  let signedIn = false;
  const app = bootStandaloneApp({
    hash: "#view=ask&range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard?")) return signedIn ? reload.promise : makeResponse(200, { data: invalid });
      if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
      if (u === "auth/login") {
        signedIn = true;
        return makeResponse(204);
      }
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  t.after(app.cleanup);

  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /dashboard panels: unknown window/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);
  const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
  input.value = "top errors?";
  input.dispatchEvent({ type: "input" });
  walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
  await flushMicrotasks();
  assert.match(app.viewEl.textContent, /Sign in/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
  pw.value = "valid-token";
  pw.dispatchEvent({ type: "keydown", key: "Enter" });
  await flushMicrotasks();
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  assert.equal(app.statusEl.textContent, "Refreshing…");
  assert.match(app.scopeEl.textContent, /cached dashboard panels: unknown window/);

  reload.resolve(makeResponse(200, { data: valid }));
  await flushMicrotasks();
  assert.match(app.scopeEl.textContent, /last 24 h · by hour/);
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);
});

test("behavioral: a stale auth failure keeps invalid-window panels labelled cached while it retries", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const invalid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  invalid.meta.start = "invalid start";
  const dashboard = makeDeferred();
  const retry = makeDeferred();
  const traces = makeDeferred();
  let dashboardCalls = 0;
  const app = bootStandaloneApp({
    hash: "#range=24",
    fetchImpl: async (url) => {
      const u = String(url);
      if (u.startsWith("api/dashboard?")) {
        dashboardCalls++;
        if (dashboardCalls === 1) return makeResponse(200, { data: invalid });
        return dashboardCalls === 2 ? dashboard.promise : retry.promise;
      }
      if (u.startsWith("api/traces?")) return traces.promise;
      if (u === "api/ask") return makeResponse(401, { error: "Unauthorized" });
      throw new Error(`unexpected fetch: ${u}`);
    },
  });
  t.after(app.cleanup);

  await flushMicrotasks();
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.equal(dashboardCalls, 2);
  app.navigateHash("#view=traces&range=24");
  app.navigateHash("#view=ask&range=24");
  const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
  input.value = "top errors?";
  input.dispatchEvent({ type: "input" });
  walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
  await flushMicrotasks();
  assert.match(app.viewEl.textContent, /Sign in/);

  traces.resolve(makeResponse(200, { data: [] }));
  await flushMicrotasks();
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  assert.equal(dashboardCalls, 2);
  assert.match(app.scopeEl.textContent, /cached dashboard panels: unknown window/);

  dashboard.resolve(makeResponse(401, { error: "Unauthorized" }));
  await flushMicrotasks();
  assert.equal(dashboardCalls, 3);
  assert.equal(app.statusEl.textContent, "Refreshing…");
  assert.match(app.scopeEl.textContent, /cached dashboard panels: unknown window/);
});

test("behavioral: a stale dashboard 401 labels the last successful panels cached while it retries", async (t) => {
  const end = new Date("2026-12-21T12:00:00Z");
  const valid = mockDashboard(new Date(end.getTime() - 24 * 3_600_000), end, "hour", null);
  const initial = makeDeferred();
  const login = makeDeferred();
  const preCookie = makeDeferred();
  const retry = makeDeferred();
  let dashboardCalls = 0;
  let loginMethod;
  const app = bootStandaloneApp({
    hash: "#view=ask&range=24",
    fetchImpl: async (url, options) => {
      if (url === "api/dashboard?time_range_hours=24") {
        return [initial, preCookie, retry][dashboardCalls++].promise;
      }
      if (url === "api/ask") return makeResponse(401, { error: "Unauthorized" });
      if (url === "auth/login") {
        loginMethod = options.method;
        return login.promise;
      }
      throw new Error(`unexpected fetch: ${url}`);
    },
  });
  t.after(app.cleanup);

  const input = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "text");
  input.value = "top errors?";
  input.dispatchEvent({ type: "input" });
  walk(app.viewEl).find((n) => n.tagName === "button" && n.textContent === "Ask").click();
  await flushMicrotasks();
  assert.match(app.viewEl.textContent, /Sign in/);

  const pw = walk(app.viewEl).find((n) => n.tagName === "input" && n.type === "password");
  pw.value = "valid-token";
  pw.dispatchEvent({ type: "keydown", key: "Enter" });
  assert.equal(loginMethod, "POST");

  initial.resolve(makeResponse(200, { data: valid }));
  await flushMicrotasks();
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  app.rangeEl.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 320));
  assert.equal(dashboardCalls, 2);

  login.resolve(makeResponse(204));
  await flushMicrotasks();
  assert.doesNotMatch(app.scopeEl.textContent, /cached/);

  preCookie.resolve(makeResponse(401, { error: "Unauthorized" }));
  await flushMicrotasks();
  assert.equal(dashboardCalls, 3);
  assert.doesNotMatch(app.viewEl.textContent, /Sign in/);
  assert.equal(app.statusEl.textContent, "Refreshing…");
  assert.match(app.scopeEl.textContent, /cached dashboard panels: last 24 h · by hour/);
});
