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
import { withScope } from "../src/ca.js";
import { mockDashboard } from "../src/mock.js";
import {
  bucketLabel,
  chartCard,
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
  lineChart,
  niceMax,
  renderAskExchangeCard,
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
  // Partial rows missing trace_id or start_ts strings must fail validation
  // before renderTraces calls .slice() / .replace().
  for (const badRow of [
    null,
    { trace_id: null, start_ts: "2026-08-06T00:00:00Z" },
    { trace_id: "t1", start_ts: null },
    { trace_id: "t1" },
    { trace_id: 123, start_ts: "2026-08-06T00:00:00Z" },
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
      data: [{ trace_id: "t1", start_ts: "2026-08-06T00:00:00Z", last_ts: "2026-08-06T00:00:01Z", duration_ms: 1000, events: 2, error_events: 1, agents: "coder" }],
    },
  });
  assert.equal(ok.length, 1);
  assert.equal(ok[0].trace_id, "t1");
  assert.deepEqual(extractTraceListRows({ structuredContent: { data: [] } }), []);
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
