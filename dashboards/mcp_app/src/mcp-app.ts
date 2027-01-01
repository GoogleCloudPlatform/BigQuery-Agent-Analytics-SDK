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

// BQAA Dashboard MCP App — UI.
// Renders inside an MCP host iframe (Claude, Goose, basic-host, …) and talks to
// the server via the ext-apps bridge. Standalone (opened directly in a browser)
// it falls back to the deterministic mock dataset for preview/QA.

import "./styles.css";
import { App } from "@modelcontextprotocol/ext-apps";
import { mockAsk, mockDashboard, mockTrace, mockTracesList, mockWidget } from "./mock.js";
import { costOf, hasModelName, isUnconfirmedZero, parsePriceInput, parseSavedPrices, priceOf, toSavedPrice } from "./prices.js";
import type { ModelCost, ModelPrice, SavedPrices } from "./prices.js";
import { compareSlowestTool, errorMessage, isErrorEvent, WIDGET_DIMENSIONS, WIDGET_MEASURES } from "./queries.js";
import { buildSpans } from "./spans.js";
import type {
  AskResult,
  DashboardData,
  OverviewStats,
  TimeBucket,
  TraceEvent,
  WidgetResult,
  WidgetSpec,
 TraceListRow,} from "./types.js";

// Shareable page state lives in the hash: #view=tokens&range=720&agent=coder
// (legacy #tokens-style hashes still work).
function parseHashState(): Record<string, string> {
  const raw = location.hash.replace(/^#/, "");
  if (!raw) return {};
  if (!raw.includes("=")) return { view: raw };
  return Object.fromEntries(new URLSearchParams(raw));
}
const HASH_STATE = parseHashState();

// Auth: never in URLs. Servers started with BQAA_AUTH_TOKEN issue an HttpOnly
// cookie via POST /auth/login; the page prompts for the token on a 401.
function authHeaders(): Record<string, string> {
  return {}; // the HttpOnly cookie rides along automatically
}

async function loginWithToken(
  token: string,
): Promise<{ ok: boolean; error?: string; status?: number; retryAfter?: string | null; rawError?: string }> {
  const res = await fetch("auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  if (res.ok) return { ok: true };
  const body: any = await res.json().catch(() => null);
  const retryAfter = res.headers?.get?.("retry-after") ?? null;
  const rawError = typeof body?.error === "string" ? body.error : "";
  return {
    ok: false,
    status: res.status,
    retryAfter,
    rawError,
    error: authFailureNote(res.status, body?.error, retryAfter),
  };
}

class HttpError extends Error {
  status: number;
  retryAfter: string | null;
  constructor(message: string, status: number, retryAfter: string | null = null) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

import {
  fmtInt, fmtCompact, fmtMs, fmtPct, fmtUSD, widgetValueFmt, toCSV, csvButton,
  bucketLabel, delegationSubtitle, toolResultError, validateTraceListRows, extractTraceListRows,
  authFailureNote, isAuthThrottleMessage,
  recordAuthThrottle, clearAuthThrottle, activeAuthThrottleNote, resolveAuthPromptNote,
  classifyStandaloneAuthFailure, applyStandaloneLoginSuccess,
  applyStandaloneDashboardSuccess, applyAuthoritativeDashboardData, applyStandaloneDashboardFailure,
  canOpenLoginPromptForEpoch, resolveHashAgentUpdate,
  renderAskExchangeCard,
  el, svgEl, showTooltip, hideTooltip, lineChart, stackedColumns,
  hBars, emptyNote, table, sparkline, deltaChip, tile, unavailableTile,
  sectionsFailed, tileRow, statefulDetails, dataTable, chartCard,
  setViewKeyProvider, setAgentSelectOptions, timeRangeArgument, resolveStandaloneTimeRange,
} from "./ui.js";
import type { HBarRow, Col, ChartData, StandaloneAuthState } from "./ui.js";
// ---------------------------------------------------------------- views (primitives live in ui.ts)

// ---------------------------------------------------------------- views

function renderOverview(d: DashboardData, main: HTMLElement): void {
  const o = d.overview;
  const p: Partial<OverviewStats> = d.prevOverview ?? {};
  const ts = d.timeseries;
  main.appendChild(
    tileRow(
      tile("Events", fmtCompact(o.total_events), undefined, ts.map((b) => b.events), {
        cur: o.total_events,
        prev: p.total_events,
        upIs: "neutral",
      }),
      tile("Sessions", fmtCompact(o.sessions), undefined, undefined, {
        cur: o.sessions,
        prev: p.sessions,
        upIs: "neutral",
      }),
      tile("Users", fmtCompact(o.users), undefined, undefined, { cur: o.users, prev: p.users, upIs: "neutral" }),
      tile("Error rate", fmtPct(o.error_rate_pct), `${fmtInt(o.errors)} errors`, ts.map((b) => b.errors), {
        cur: o.error_rate_pct,
        prev: p.error_rate_pct,
        upIs: "bad",
      }),
      tile("P95 latency", fmtMs(o.p95_latency_ms), "all events", ts.map((b) => b.p95_latency_ms), {
        cur: o.p95_latency_ms,
        prev: p.p95_latency_ms,
        upIs: "bad",
      }),
    ),
  );

  const events = chartCard("Events over time", null, [
    { name: "Events", cssVar: "--s1", kind: "line" },
    { name: "Errors", cssVar: "--s8", kind: "line" },
  ], "half");
  main.appendChild(events.card); // attach before measuring width
  lineChart(
    events.body,
    ts,
    [
      { name: "Events", cssVar: "--s1", values: ts.map((b) => b.events) },
      { name: "Errors", cssVar: "--s8", values: ts.map((b) => b.errors) },
    ],
    {
      yFmt: (v) => fmtInt(v),
      granularity: d.meta.granularity,
      ariaLabel: "Events and errors over time",
      areaFirst: true,
      sectionError: d.meta.section_errors?.timeseries,
    },
  );
  if (ts.length) {
    events.card.appendChild(
      dataTable({
        head: ["Bucket", "Events", "Errors"],
        rows: ts.map((b) => [bucketLabel(b.ts, d.meta.granularity), fmtInt(b.events), fmtInt(b.errors)]),
      }),
    );
  }

  const lat = chartCard("LLM latency over time", null, [
    { name: "p50", cssVar: "--s1", kind: "line" },
    { name: "p95", cssVar: "--s2", kind: "line" },
  ], "half");
  main.appendChild(lat.card);
  lineChart(
    lat.body,
    ts,
    [
      { name: "p50", cssVar: "--s1", values: ts.map((b) => b.p50_latency_ms) },
      { name: "p95", cssVar: "--s2", values: ts.map((b) => b.p95_latency_ms) },
    ],
    {
      yFmt: fmtMs,
      granularity: d.meta.granularity,
      ariaLabel: "LLM latency percentiles over time",
      sectionError: d.meta.section_errors?.timeseries,
    },
  );
  if (ts.length) {
    lat.card.appendChild(
      dataTable({
        head: ["Bucket", "p50", "p95"],
        rows: ts.map((b) => [bucketLabel(b.ts, d.meta.granularity), fmtMs(b.p50_latency_ms), fmtMs(b.p95_latency_ms)]),
      }),
    );
  }
}

function renderLatency(d: DashboardData, main: HTMLElement): void {
  const rows = d.latencyByAgent;
  const lt = d.latencyTotals;
  // #2(r19): each group average describes only its MEASURED rows — weighting
  // by r.calls lets groups with missing measurements dilute the global tile
  // (100ms x 1-sample group with 99 unmeasured rows outweighed a 1000ms group)
  const wavg = (
    get: (r: (typeof rows)[0]) => number | null,
    samplesOf: (r: (typeof rows)[0]) => number,
  ): number | null => {
    let num = 0;
    let den = 0;
    for (const r of rows) {
      const v = get(r);
      const w = samplesOf(r);
      if (v != null && w > 0) {
        num += v * w;
        den += w;
      }
    }
    return den ? num / den : null;
  };
  // #636: prefer pre-LIMIT window totals so tiles cover all groups, not top 30
  const calls = lt ? lt.total_calls : rows.reduce((a, r) => a + r.calls, 0);
  const avgTotalMs = lt ? lt.avg_total_ms : wavg((r) => r.avg_total_ms, (r) => r.latency_samples ?? r.calls);
  const avgTtftMs = lt ? lt.avg_ttft_ms : wavg((r) => r.avg_ttft_ms, (r) => r.ttft_samples ?? r.calls);
  const slowest = rows[0];
  const latErr = sectionsFailed(d, "latency");
  main.appendChild(
    latErr
      ? tileRow(
          unavailableTile("Successful responses"),
          unavailableTile("Avg latency"),
          unavailableTile("Avg TTFT"),
          unavailableTile("Slowest p95"),
        )
      : tileRow(
          // #1(r16): this counts the latency section's population — responses
          // with measured latency — not attempts; the label must not claim more
          tile("Successful responses", fmtCompact(calls)),
          tile("Avg latency", fmtMs(avgTotalMs)),
          tile("Avg TTFT", fmtMs(avgTtftMs)),
          tile(
            "Slowest p95",
            fmtMs(slowest?.p95_total_ms),
            slowest ? `${slowest.agent} · ${slowest.model_id ?? "?"}` : undefined,
          ),
        ),
  );

  const bars = chartCard("p95 latency by agent and model", "LLM_RESPONSE events, sorted by p95", []);
  hBars(
    bars.body,
    rows.slice(0, 12).map((r) => ({
      label: `${r.agent} · ${r.model_id ?? "?"}`,
      segs: [{ cssVar: "--s1", value: r.p95_total_ms ?? 0 }],
      display: fmtMs(r.p95_total_ms),
      tooltipTitle: `${r.agent} · ${r.model_id ?? "?"}`,
      tooltipRows: [
        { name: "responses", value: fmtInt(r.calls) },
        { name: "p50", value: fmtMs(r.p50_total_ms), cssVar: "--s1" },
        { name: "p95", value: fmtMs(r.p95_total_ms), cssVar: "--s1" },
        { name: "p99", value: fmtMs(r.p99_total_ms), cssVar: "--s1" },
        { name: "avg TTFT", value: fmtMs(r.avg_ttft_ms) },
      ],
    })),
    d.meta.section_errors?.latency,
  );
  main.appendChild(bars.card);

  const latTruncated = lt && lt.total_groups > rows.length;
  const tbl = chartCard(
    latTruncated ? "Top agents" : "All agents",
    latTruncated ? `showing top ${rows.length} of ${fmtInt(lt.total_groups)} agent × model groups by p95 — tiles above reflect all groups` : null,
    [],
  );
  table(tbl.body, [
    { label: "Agent", get: (r) => `${r.agent} · ${r.model_id ?? "?"}` },
    { label: "Responses", get: (r) => fmtInt(r.calls) },
    { label: "Avg", get: (r) => fmtMs(r.avg_total_ms) },
    { label: "Avg TTFT", get: (r) => fmtMs(r.avg_ttft_ms) },
    { label: "p50", get: (r) => fmtMs(r.p50_total_ms) },
    { label: "p95", get: (r) => fmtMs(r.p95_total_ms) },
    { label: "p99", get: (r) => fmtMs(r.p99_total_ms) },
  ], rows, d.meta.section_errors?.latency);
  main.appendChild(tbl.card);
}

function renderTokens(d: DashboardData, main: HTMLElement): void {
  const prompt = d.timeseries.reduce((a, b) => a + b.prompt_tokens, 0);
  const completion = d.timeseries.reduce((a, b) => a + b.completion_tokens, 0);
  const llmCalls = d.timeseries.reduce((a, b) => a + b.llm_calls, 0);
  // #2(r16): tokens exist only on successful responses — dividing response
  // tokens by ATTEMPTS understates the average
  const llmResponses = d.timeseries.reduce((a, b) => a + (b.llm_responses ?? b.llm_calls), 0);
  // #1(r18): the average's NUMERATOR is successful-response tokens too — a
  // failed response can bill tokens, and mixing billed tokens over a
  // successful-only denominator overstates the average
  const okTokens = d.timeseries.reduce(
    (a, b) => a + (b.ok_prompt_tokens ?? b.prompt_tokens) + (b.ok_completion_tokens ?? b.completion_tokens),
    0,
  );
  // #2(r19): divide by responses that REPORTED tokens, matching the models
  // table's AVG-over-non-null semantics
  const tokenSamples = d.timeseries.reduce((a, b) => a + (b.token_samples ?? b.llm_responses ?? b.llm_calls), 0);
  const tsErr = sectionsFailed(d, "timeseries");
  main.appendChild(
    tsErr
      ? tileRow(
          unavailableTile("Total tokens"),
          unavailableTile("Prompt tokens"),
          unavailableTile("Completion tokens"),
          unavailableTile("Avg tokens / response"),
        )
      : tileRow(
          tile("Total tokens", fmtCompact(prompt + completion), undefined, d.timeseries.map((b) => b.prompt_tokens + b.completion_tokens)),
          tile("Prompt tokens", fmtCompact(prompt), undefined, d.timeseries.map((b) => b.prompt_tokens)),
          tile("Completion tokens", fmtCompact(completion), undefined, d.timeseries.map((b) => b.completion_tokens)),
          tile(
            "Avg tokens / response",
            tokenSamples ? fmtCompact(okTokens / tokenSamples) : "—",
            `${fmtCompact(tokenSamples)} measured of ${fmtCompact(llmResponses)} responses · ${fmtCompact(llmCalls)} attempts`,
          ),
        ),
  );

  const cols = chartCard("Token usage over time", null, [
    { name: "Prompt", cssVar: "--s1", kind: "rect" },
    { name: "Completion", cssVar: "--s2", kind: "rect" },
  ]);
  main.appendChild(cols.card);
  stackedColumns(
    cols.body,
    d.timeseries,
    [
      { name: "Prompt", cssVar: "--s1", values: d.timeseries.map((b) => b.prompt_tokens) },
      { name: "Completion", cssVar: "--s2", values: d.timeseries.map((b) => b.completion_tokens) },
    ],
    {
      yFmt: (v) => fmtCompact(v),
      granularity: d.meta.granularity,
      ariaLabel: "Prompt and completion tokens over time",
      sectionError: d.meta.section_errors?.timeseries,
    },
  );
  if (d.timeseries.length) {
    cols.card.appendChild(
      dataTable({
        head: ["Bucket", "Prompt", "Completion"],
        rows: d.timeseries.map((b) => [
          bucketLabel(b.ts, d.meta.granularity),
          fmtInt(b.prompt_tokens),
          fmtInt(b.completion_tokens),
        ]),
      }),
    );
  }

  const models = chartCard("Model comparison", "LLM_RESPONSE and LLM_ERROR events", [], "half");
  table(models.body, [
    { label: "Model", get: (r) => r.model_id ?? "?" },
    { label: "Calls", get: (r) => fmtInt(r.calls) },
    { label: "Err %", get: (r) => fmtPct(r.error_rate_pct) },
    { label: "Avg prompt", get: (r) => fmtCompact(r.avg_prompt_tokens) },
    { label: "Avg compl.", get: (r) => fmtCompact(r.avg_completion_tokens) },
    { label: "Avg latency", get: (r) => fmtMs(r.avg_latency_ms) },
    { label: "p95", get: (r) => fmtMs(r.p95_latency_ms) },
    { label: "Avg TTFT", get: (r) => fmtMs(r.avg_ttft_ms) },
  ], d.modelComparison, d.meta.section_errors?.models);
  main.appendChild(models.card);

  const sessions = chartCard("Top sessions by tokens", "cost estimation: multiply by your per-model prices", [], "half");
  table(sessions.body, [
    { label: "Session", get: (r) => r.session_id.length > 24 ? `${r.session_id.slice(0, 24)}…` : r.session_id },
    { label: "Model", get: (r) => r.model_id ?? "?" },
    { label: "Calls", get: (r) => fmtInt(r.llm_calls) },
    { label: "Prompt", get: (r) => fmtCompact(r.total_prompt_tokens) },
    { label: "Completion", get: (r) => fmtCompact(r.total_completion_tokens) },
    { label: "Total", get: (r) => fmtCompact(r.total_tokens) },
    {
      label: "Trace",
      get: (r) => r.trace_ids?.[0] ?? "—",
      cell: (r) => {
        const tid = r.trace_ids?.[0];
        if (!tid) return el("span", undefined, "—");
        const b = el("button", "link-btn", "View");
        b.setAttribute("aria-label", `View trace for session ${r.session_id}`);
        b.addEventListener("click", () => void showTrace(tid));
        return b;
      },
    },
  ], d.topSessions, d.meta.section_errors?.sessions);
  main.appendChild(sessions.card);
}

function renderTools(d: DashboardData, main: HTMLElement): void {
  const rows = d.toolStats;
  const tt = d.toolTotals;
  // #636: prefer pre-LIMIT window totals so quiet failing/slow tools outside
  // the top-30 call volume slice are still reflected in KPI tiles.
  const calls = tt ? tt.total_calls : rows.reduce((a, r) => a + r.total_calls, 0);
  const failures = tt ? tt.failures : rows.reduce((a, r) => a + r.failures, 0);
  const slowest = tt
    ? tt.slowest_p95_ms != null
      ? { tool_name: tt.slowest_tool, tool_origin: tt.slowest_tool_origin ?? null, p95_latency_ms: tt.slowest_p95_ms }
      : undefined
    : [...rows].filter((r) => r.p95_latency_ms != null).sort(compareSlowestTool)[0];
  const slowestLabel = slowest
    ? `${slowest.tool_name ?? "?"}${slowest.tool_origin ? ` (${slowest.tool_origin})` : ""}`
    : undefined;
  const toolsErr = sectionsFailed(d, "tools");
  main.appendChild(
    toolsErr
      ? tileRow(unavailableTile("Tool calls"), unavailableTile("Failures"), unavailableTile("Slowest tool p95"))
      : tileRow(
          tile("Tool calls", fmtCompact(calls)),
          tile("Failures", fmtCompact(failures), calls ? `${((failures / calls) * 100).toFixed(2)}% of calls` : undefined),
          tile("Slowest tool p95", fmtMs(slowest?.p95_latency_ms), slowestLabel),
        ),
  );

  const bars = chartCard("Calls by tool", "TOOL_COMPLETED and TOOL_ERROR events", [
    { name: "Succeeded", cssVar: "--s1", kind: "rect" },
    { name: "Failed", cssVar: "--s8", kind: "rect" },
  ]);
  hBars(
    bars.body,
    rows.slice(0, 12).map((r) => ({
      label: `${r.tool_name ?? "?"}${r.tool_origin ? ` (${r.tool_origin})` : ""}`,
      segs: [
        { cssVar: "--s1", value: r.total_calls - r.failures },
        { cssVar: "--s8", value: r.failures },
      ],
      display: `${fmtCompact(r.total_calls)} · ${fmtPct(r.fail_rate_pct)} fail`,
      tooltipTitle: r.tool_name ?? "?",
      tooltipRows: [
        { name: "calls", value: fmtInt(r.total_calls) },
        { name: "succeeded", value: fmtInt(r.total_calls - r.failures), cssVar: "--s1" },
        { name: "failed", value: fmtInt(r.failures), cssVar: "--s8" },
        { name: "avg latency", value: fmtMs(r.avg_latency_ms) },
        { name: "p95 latency", value: fmtMs(r.p95_latency_ms) },
      ],
    })),
    d.meta.section_errors?.tools,
  );
  main.appendChild(bars.card);

  const toolsTruncated = tt && tt.total_groups > rows.length;
  const tbl = chartCard(
    toolsTruncated ? "Top tools" : "All tools",
    toolsTruncated ? `showing top ${rows.length} of ${fmtInt(tt.total_groups)} tool groups by calls — tiles above reflect all tools` : null,
    [],
  );
  table(tbl.body, [
    { label: "Tool", get: (r) => r.tool_name ?? "?" },
    { label: "Origin", get: (r) => r.tool_origin ?? "—" },
    { label: "Calls", get: (r) => fmtInt(r.total_calls) },
    { label: "Failures", get: (r) => fmtInt(r.failures) },
    { label: "Fail %", get: (r) => fmtPct(r.fail_rate_pct) },
    { label: "Avg", get: (r) => fmtMs(r.avg_latency_ms) },
    { label: "p95", get: (r) => fmtMs(r.p95_latency_ms) },
  ], rows, d.meta.section_errors?.tools);
  main.appendChild(tbl.card);
}

// ---------------------------------------------------------------- cost view
// Cost = tokens × an editable price book. Prices are deliberately user-owned
// (per-token rates vary by contract/region); defaults are labeled estimates.

// A model without a price has an UNKNOWN cost, never $0 (#1015): prices.ts
// decides that once for the tiles, the table, the chart and the CSV files.

const PRICE_BOOK_KEY = "bqaa-price-book";
const NO_PRICE = "no price set";

// Hosts can block storage in the iframe. Applied prices then live here until
// the page is reloaded.
let unstoredPrices: string | null = null;

function loadSavedPrices(): SavedPrices {
  if (unstoredPrices != null) return parseSavedPrices(unstoredPrices);
  try {
    return parseSavedPrices(localStorage.getItem(PRICE_BOOK_KEY));
  } catch {
    return parseSavedPrices(null);
  }
}

function storePrices(book: SavedPrices): void {
  const json = JSON.stringify(Object.fromEntries(book));
  try {
    localStorage.setItem(PRICE_BOOK_KEY, json);
    unstoredPrices = null;
  } catch {
    unstoredPrices = json;
  }
}

interface CostRow {
  modelId: string | null;
  model: string;
  calls: number;
  promptTot: number;
  completionTot: number;
  price: ModelPrice;
  cost: ModelCost | null; // null: used tokens and has no price
}

function renderCost(d: DashboardData, main: HTMLElement): void {
  const saved = loadSavedPrices();
  // #4(r24): a truncated model breakdown cannot price cost truthfully —
  // treat it exactly like a failed models section
  const modelsErr =
    sectionsFailed(d, "models") ??
    (d.models_truncated ? "model breakdown truncated (too many distinct models) — cost pricing would be incomplete" : null);
  // #2(r15)/#3(r19): the cost-over-time series depends on the timeseries
  // (axis) AND cost_buckets (values) sections — either failing suppresses
  // the chart's export instead of offering a false file
  const costTsErr = sectionsFailed(d, "timeseries", "cost_buckets");
  // exact token sums from the models section — never average × attempts
  const rows: CostRow[] = d.modelComparison.map((m) => {
    const price = priceOf(saved, m.model_id);
    const promptTot = m.total_prompt_tokens ?? 0;
    const completionTot = m.total_completion_tokens ?? 0;
    return {
      modelId: m.model_id,
      model: m.model_id?.trim() ? m.model_id : "?",
      calls: m.calls,
      promptTot,
      completionTot,
      price,
      cost: costOf(price, promptTot, completionTot),
    };
  });
  const totalIn = rows.reduce((a, r) => a + (r.cost?.costIn ?? 0), 0);
  const totalOut = rows.reduce((a, r) => a + (r.cost?.costOut ?? 0), 0);
  const total = totalIn + totalOut;
  // Totals cover priced models only and say so. Models without tokens need no
  // price, so they are on neither side of "3 of 5 models priced".
  const usedRows = rows.filter((r) => r.promptTot > 0 || r.completionTot > 0);
  const pricedCount = usedRows.filter((r) => r.cost).length;
  const nonePriced = usedRows.length > 0 && pricedCount === 0;
  const coverage =
    pricedCount === usedRows.length ? undefined : nonePriced ? NO_PRICE : `${pricedCount} of ${usedRows.length} models priced`;
  const costText = (v: number): string => (nonePriced ? "—" : fmtUSD(v));
  const sessionsText = `${fmtCompact(d.overview.sessions)} sessions`;

  main.appendChild(
    modelsErr
      ? tileRow(
          unavailableTile("Est. total cost"),
          unavailableTile("Prompt cost"),
          unavailableTile("Completion cost"),
          unavailableTile("Cost / session"),
        )
      : tileRow(
          tile("Est. total cost", costText(total), coverage ?? "editable price book below"),
          tile("Prompt cost", costText(totalIn), coverage),
          tile("Completion cost", costText(totalOut), coverage),
          tile(
            "Cost / session",
            d.overview.sessions ? costText(total / d.overview.sessions) : "—",
            coverage ? `${sessionsText} · ${coverage}` : sessionsText,
          ),
        ),
  );

  // #3(r19): EXACT per-bucket cost — each bucket's billed tokens are priced
  // with that bucket's own model mix. Proportional smearing of the window
  // total reversed day-to-day comparisons when the mix shifted.
  const costByTs = new Map<string, number>();
  // One model without a price makes its buckets too low, so the whole series
  // is hidden. Both sections count: they come from separate queries.
  const unpricedIds = new Set<string | null>(rows.filter((r) => !r.cost).map((r) => r.modelId));
  for (const cb of d.costBuckets ?? []) {
    const c = costOf(priceOf(saved, cb.model_id), cb.prompt_tokens, cb.completion_tokens);
    if (c) costByTs.set(cb.ts, (costByTs.get(cb.ts) ?? 0) + c.cost);
    else unpricedIds.add(cb.model_id);
  }
  const costSeries = d.timeseries.map((b) => costByTs.get(b.ts) ?? 0);
  // #11: a CSV of zeros computed from failed pricing data would be a false
  // export — the action only exists when the pricing inputs are available
  const trend = chartCard(
    "Estimated cost over time",
    "each bucket priced with its own model mix",
    [],
    "full",
    modelsErr || costTsErr || d.cost_buckets_truncated || unpricedIds.size
      ? undefined
      : {
          filename: "cost-over-time.csv",
          get: () => ({
            head: ["Bucket", "Est. cost"],
            rows: d.timeseries.map((b, i) => [bucketLabel(b.ts, d.meta.granularity), costSeries[i].toFixed(4)]),
          }),
        },
  );
  main.appendChild(trend.card);
  if (modelsErr) {
    // #4: without model pricing data the trend would be a plausible $0 chart
    emptyNote(trend.body, modelsErr);
    return renderCostRest(d, main, rows, modelsErr);
  }
  if (costTsErr) {
    // #2(r20): missing buckets are UNKNOWN cost, not zero cost — suppress the
    // chart and table entirely, exactly like the CSV
    emptyNote(trend.body, costTsErr);
    return renderCostRest(d, main, rows, null);
  }
  if (d.cost_buckets_truncated) {
    // #1(r22): the server MEASURED the overflow (cap+1 fetch) — an exactly
    // cap-sized complete series stays trusted; a flagged one is unavailable
    emptyNote(trend.body, "cost series exceeds the transport bound for this window — narrow the time range");
    return renderCostRest(d, main, rows, null);
  }
  if (unpricedIds.size) {
    trend.body.appendChild(el("div", "empty", unpricedTrendNote([...unpricedIds])));
    return renderCostRest(d, main, rows, null);
  }
  lineChart(
    trend.body,
    d.timeseries,
    [{ name: "Est. cost", cssVar: "--s1", values: costSeries }],
    {
      yFmt: (v) => fmtUSD(v),
      granularity: d.meta.granularity,
      ariaLabel: "Estimated cost over time",
      areaFirst: true,
      sectionError: d.meta.section_errors?.timeseries,
    },
  );
  if (d.timeseries.length) {
    trend.card.appendChild(
      dataTable({
        head: ["Bucket", "Est. cost"],
        rows: d.timeseries.map((b, i) => [bucketLabel(b.ts, d.meta.granularity), fmtUSD(costSeries[i])]),
      }),
    );
  }

  renderCostRest(d, main, rows, modelsErr);
}

function unpricedTrendNote(modelIds: Array<string | null>): string {
  const named = modelIds.filter(hasModelName);
  return [
    named.length ? `No price set for: ${named.join(", ")}.` : "",
    named.length < modelIds.length ? "Some tokens have no model name and can't be priced." : "",
    "Cost over time needs both prices for every model.",
  ].filter(Boolean).join(" ");
}

function renderCostRest(d: DashboardData, main: HTMLElement, rows: CostRow[], modelsErr: string | null): void {
  const byModel = chartCard(
    "Cost by model",
    "estimates — tokens × your price book",
    [],
    "half",
    modelsErr
      ? undefined
      : {
          filename: "cost-by-model.csv",
          get: () => ({
            head: ["Model", "Calls", "Prompt tokens", "Completion tokens", "$/1M in", "$/1M out", "Est. cost"],
            rows: rows.map((r) => [r.model, String(r.calls), String(r.promptTot), String(r.completionTot), String(r.price.in ?? ""), String(r.price.out ?? ""), r.cost?.cost.toFixed(4) ?? ""]),
          }),
        },
  );
  table(byModel.body, [
    { label: "Model", get: (r) => r.model },
    { label: "Calls", get: (r) => fmtInt(r.calls) },
    { label: "Prompt", get: (r) => fmtCompact(r.promptTot) },
    { label: "Completion", get: (r) => fmtCompact(r.completionTot) },
    { label: "Est. cost", get: (r) => (r.cost ? fmtUSD(r.cost.cost) : NO_PRICE) },
  ], rows, d.meta.section_errors?.models);
  main.appendChild(byModel.card);

  const editor = chartCard("Price book", "$ per 1M tokens — edit to match your contract; stored locally. Empty means no price set, 0 means free.", [], "half");
  const grid = el("div", "price-grid");
  grid.appendChild(el("span", "price-head", "Model"));
  grid.appendChild(el("span", "price-head", "$/1M prompt"));
  grid.appendChild(el("span", "price-head", "$/1M completion"));
  const inputs: Array<{ model: string; inEl: HTMLInputElement; outEl: HTMLInputElement }> = [];
  const priceable = rows.filter((r) => hasModelName(r.modelId));
  for (const r of priceable) {
    grid.appendChild(el("span", "price-model", r.model));
    const inEl = el("input") as HTMLInputElement;
    inEl.type = "number";
    inEl.step = "0.01";
    inEl.min = "0";
    inEl.placeholder = "not set";
    inEl.value = String(r.price.in ?? "");
    inEl.setAttribute("aria-label", `${r.model} prompt price per 1M tokens`);
    const outEl = el("input") as HTMLInputElement;
    outEl.type = "number";
    outEl.step = "0.01";
    outEl.min = "0";
    outEl.placeholder = "not set";
    outEl.value = String(r.price.out ?? "");
    outEl.setAttribute("aria-label", `${r.model} completion price per 1M tokens`);
    grid.appendChild(inEl);
    grid.appendChild(outEl);
    inputs.push({ model: r.model, inEl, outEl });
  }
  editor.body.appendChild(grid);
  const names = (list: CostRow[]): string => list.map((r) => r.model).join(", ");
  const unpriced = priceable.filter((r) => !r.cost);
  if (unpriced.length) {
    editor.body.appendChild(el("div", "sub", `No price set for: ${names(unpriced)} — left out of the totals until both prices are set.`));
  }
  if (rows.some((r) => !r.cost && !hasModelName(r.modelId))) {
    editor.body.appendChild(el("div", "sub", "Tokens with no model name can't be priced — they are left out of the totals."));
  }
  const saved = loadSavedPrices();
  const oldZeros = priceable.filter((r) => isUnconfirmedZero(saved, r.model));
  if (oldZeros.length) {
    editor.body.appendChild(el("div", "sub", `Saved earlier as 0 and now read as not set: ${names(oldZeros)} — if a model is free, enter its 0 once more.`));
  }
  if (unstoredPrices != null) {
    editor.body.appendChild(el("div", "sub", "These prices could not be stored — they are lost when the page is reloaded."));
  }
  const save = el("button", "trace-close", "Apply prices");
  save.addEventListener("click", () => {
    // merge visible edits into the existing book — filtered views must not
    // silently delete or change prices for models that are not on screen
    const book = loadSavedPrices();
    for (const { model, inEl, outEl } of inputs) {
      book.set(model, toSavedPrice({ in: parsePriceInput(inEl.value), out: parsePriceInput(outEl.value) }));
    }
    storePrices(book);
    renderView();
  });
  editor.body.appendChild(save);
  main.appendChild(editor.card);
}

// ---------------------------------------------------------------- agents view

function renderAgents(d: DashboardData, main: HTMLElement): void {
  const deleg = d.delegation ?? [];
  const hitl = d.hitl ?? [];
  const dt = d.delegationTotals;
  const ht = d.hitlTotals;
  // #636: prefer pre-LIMIT window totals over the top-30 slice
  const delegTotal = dt ? dt.total_delegations : deleg.reduce((a, r) => a + r.delegation_count, 0);
  const delegPairs = dt ? dt.total_pairs : deleg.length;
  const hitlTotal = ht ? ht.total_requests : hitl.reduce((a, r) => a + r.total_requests, 0);
  const hitlDone = ht ? ht.completed : hitl.reduce((a, r) => a + r.completed, 0);
  const delegErr = sectionsFailed(d, "delegation");
  const hitlErr = sectionsFailed(d, "hitl");
  main.appendChild(
    tileRow(
      tile("Agents", fmtCompact(d.overview.agents)),
      delegErr
        ? unavailableTile("Delegations")
        : tile("Delegations", fmtCompact(delegTotal), `${fmtInt(delegPairs)} parent→child pairs`),
      hitlErr ? unavailableTile("HITL requests") : tile("HITL requests", fmtCompact(hitlTotal)),
      hitlErr
        ? unavailableTile("HITL completion")
        : tile("HITL completion", hitlTotal ? fmtPct(Math.round((hitlDone / hitlTotal) * 1000) / 10) : "—", hitlTotal ? `${fmtInt(hitlDone)} answered` : undefined),
    ),
  );

  // #8(r7): a header-only CSV from a failed query looks like a real no-data
  // result — the export exists only when the section succeeded
  const DELEG_CHART_LIMIT = 12;
  const bars = chartCard(
    "Delegation map",
    delegationSubtitle(deleg.length, delegPairs, DELEG_CHART_LIMIT),
    [],
    "full",
    delegErr
      ? undefined
      : {
          filename: "delegation.csv",
          get: () => ({
            head: ["Parent", "Child", "Delegations", "Unique traces"],
            rows: deleg.map((r) => [r.parent_agent, r.child_agent, String(r.delegation_count), String(r.unique_traces)]),
          }),
        },
  );
  hBars(
    bars.body,
    deleg.slice(0, DELEG_CHART_LIMIT).map((r) => ({
      label: `${r.parent_agent} → ${r.child_agent}`,
      segs: [{ cssVar: "--s1", value: r.delegation_count }],
      display: fmtCompact(r.delegation_count),
      tooltipTitle: `${r.parent_agent} → ${r.child_agent}`,
      tooltipRows: [
        { name: "delegations", value: fmtInt(r.delegation_count), cssVar: "--s1" },
        { name: "unique traces", value: fmtInt(r.unique_traces) },
      ],
    })),
    d.meta.section_errors?.delegation,
  );
  if (deleg.length) {
    const dtLabel =
      delegPairs > deleg.length
        ? `Show data (top ${deleg.length} of ${fmtInt(delegPairs)} pairs)`
        : deleg.length > DELEG_CHART_LIMIT
          ? `Show data (all ${fmtInt(deleg.length)} pairs)`
          : "Show data";
    bars.card.appendChild(
      dataTable(
        {
          head: ["Parent", "Child", "Delegations", "Unique traces"],
          rows: deleg.map((r) => [r.parent_agent, r.child_agent, fmtInt(r.delegation_count), fmtInt(r.unique_traces)]),
        },
        undefined,
        dtLabel,
      ),
    );
  }
  main.appendChild(bars.card);

  const hitlTruncated = ht && ht.total_groups > hitl.length;
  const tbl = chartCard(
    "Human-in-the-loop",
    hitlTruncated
      ? `requests vs completions by type (showing top ${hitl.length} of ${fmtInt(ht.total_groups)} groups)`
      : "requests vs completions by type",
    [],
    "full",
    hitlErr
      ? undefined
      : {
          filename: "hitl.csv",
          get: () => ({
            head: ["Agent", "Type", "Requests", "Completed", "Avg wait s", "Max wait s"],
            rows: hitl.map((r) => [r.agent ?? "?", r.request_type ?? "?", String(r.total_requests), String(r.completed), String(r.avg_wait_sec ?? ""), String(r.max_wait_sec ?? "")]),
          }),
        },
  );
  table(tbl.body, [
    { label: "Agent", get: (r) => r.agent ?? "?" },
    { label: "Type", get: (r) => r.request_type ?? "?" },
    { label: "Requests", get: (r) => fmtInt(r.total_requests) },
    { label: "Completed", get: (r) => fmtInt(r.completed) },
    { label: "Completion %", get: (r) => (r.total_requests ? fmtPct(Math.round((r.completed / r.total_requests) * 1000) / 10) : "—") },
    { label: "Avg wait", get: (r) => (r.avg_wait_sec == null ? "—" : fmtMs(r.avg_wait_sec * 1000)) },
    { label: "Max wait", get: (r) => (r.max_wait_sec == null ? "—" : fmtMs(r.max_wait_sec * 1000)) },
  ], hitl, d.meta.section_errors?.hitl);
  main.appendChild(tbl.card);
}

// ---------------------------------------------------------------- explore view
// The Langfuse-style widget builder: measure × dimension × filters, with a
// BigQuery dry-run cost preview before executing.

interface ExploreState {
  spec: WidgetSpec;
  result: WidgetResult | null;
  estimate: number | null;
  note: string;
}

const explore: ExploreState = {
  spec: { v: 1, measure: "events", dimension: "time", filters: {} },
  result: null,
  estimate: null,
  note: "",
};

// #8: only the most recent Estimate/Run may publish into explore state — a
// slow older response must never overwrite a newer selection's results.
let exploreOpSeq = 0;
// The window used by the current Explore operation or host push. null is the
// unresolved standalone default; undefined means no scoped operation exists.
let exploreWindowHours: number | null | undefined;

function exploreSpecChanged(): void {
  exploreOpSeq++; // cancels any in-flight op's right to publish
  widgetAbort?.abort(); // and stops its HTTP request outright (#15)
  embeddedWidgetQueued = null; // #4(r11): queued actions belong to the old intent
  explore.estimate = null;
  explore.result = null;
  explore.note = ""; // #6(r10): a superseded op must not leave "Running..." behind
  exploreWindowHours = undefined;
}

// #9/#21: the effective window can differ from the preset control (e.g. a
// render_widget push or a non-preset host window) — queries must follow it.
let effectiveHours: number | null = null;

const SERVER_DEFAULT_VALUE = "server-default";

function currentHours(): number {
  return effectiveHours ?? (rangeEl.value === SERVER_DEFAULT_VALUE ? 168 : Number(rangeEl.value) || 168);
}

function windowScopeText(hours: number): string {
  return `last ${hours % 24 === 0 && hours >= 48 ? `${hours / 24} days` : `${hours} h`}`;
}

function hasKnownWindow(): boolean {
  return (data != null || serverWindowLearned) && rangeEl.value !== SERVER_DEFAULT_VALUE;
}

function isPresetRange(val: string): boolean {
  return val !== SERVER_DEFAULT_VALUE && [...rangeEl.options].some((o) => o.value === val && !o.dataset?.dynamic);
}

function ensureServerDefaultOption(): void {
  let opt = [...rangeEl.options].find((o) => o.value === SERVER_DEFAULT_VALUE);
  if (!opt) {
    opt = el("option", undefined, "Server default") as HTMLOptionElement;
    opt.value = SERVER_DEFAULT_VALUE;
    if (rangeEl.firstChild && typeof rangeEl.insertBefore === "function") {
      rangeEl.insertBefore(opt, rangeEl.firstChild);
    } else {
      rangeEl.appendChild(opt);
    }
  }
  rangeEl.value = SERVER_DEFAULT_VALUE;
}

function clearServerDefaultOption(): void {
  [...rangeEl.options].find((o) => o.value === SERVER_DEFAULT_VALUE)?.remove();
}

function selectRangeHours(hours: number): void {
  clearServerDefaultOption();
  let option = [...rangeEl.options].find((o) => o.value === String(hours));
  if (!option) {
    option = document.createElement("option");
    option.value = String(hours);
    option.textContent = windowScopeText(hours).replace(/^last/, "Last");
    option.dataset.dynamic = "true";
    rangeEl.appendChild(option);
  }
  rangeEl.value = String(hours);
  effectiveHours = option.dataset.dynamic ? hours : null;
}

// Before the first standalone dashboard response, the selected server-default
// state has no known duration. Omit the window so /api/widget uses the same
// configured default as /api/dashboard. An explicit range choice or loaded
// dashboard makes the window authoritative.
function standaloneQueryHours(): number | null {
  if (effectiveHours != null) return effectiveHours;
  return resolveStandaloneTimeRange(rangeTouched, hasKnownWindow(), currentHours());
}

function currentQueryHours(): number | null {
  return embedded || !location.protocol.startsWith("http") ? currentHours() : standaloneQueryHours();
}

function adoptWidgetWindow(window: WidgetResult["window"] | undefined): void {
  if (!window?.start || !window?.end) return;
  const hours = Math.round((Date.parse(window.end) - Date.parse(window.start)) / 3_600_000);
  if (!Number.isInteger(hours) || hours <= 0) return;
  const unresolvedServerDefault = !embedded && rangeEl.value === SERVER_DEFAULT_VALUE && !rangeTouched && effectiveHours == null;
  const agent = currentAgent();
  const previousHours = currentHours();
  selectRangeHours(hours);
  if (!embedded) serverWindowLearned = true;
  if (unresolvedServerDefault) restampServerDefaultTraces(agent, hours, agent);
  else if (hours !== previousHours) invalidateTrace();
}

// #1(r24): the ACTIVE agent scope — a pending share-link/host agent outranks
// the select while the refresh that will adopt it is still in flight. Every
// query surface (Ask, traces, scope labels) must resolve through this, never
// read agentEl.value directly.
// The agent the CURRENTLY RUNNING refresh queried with — refresh() consumes
// pendingAgent at start, so without this the pending scope would vanish for
// the whole in-flight window (the round-24 Ask repro).
let inflightAgent: string | undefined;

function currentAgent(): string {
  if (authState.pendingAgent !== undefined) return authState.pendingAgent; // queued, newest intent
  if (inflightAgent !== undefined) return inflightAgent; // running refresh's scope
  return agentEl.value; // published, authoritative
}

// #15: superseded standalone widget requests are aborted, not just ignored
let widgetAbort: AbortController | null = null;
// #13(r9): embedded widget calls are uncancellable — allow only one in flight.
// #7(r10): while one is in flight, the LATEST user action queues instead of
// failing; it dispatches when the dispatcher frees, so Estimate→Run publishes
// the Run, not an error.
let embeddedWidgetBusy = false;
// #4(r10/r11): the queued action remembers the intent epoch it was created
// under; any scope/spec change advances exploreOpSeq AND clears the queue, and
// the dequeue re-checks the epoch so captured work can never outlive intent.
let embeddedWidgetQueued: { action: () => Promise<void>; epoch: number } | null = null;

function dispatchWidgetAction(action: () => Promise<void>): void {
  if (embedded && embeddedWidgetBusy) {
    embeddedWidgetQueued = { action, epoch: exploreOpSeq }; // latest wins
    explore.note = "Waiting for the previous request to settle…";
    renderView();
    return;
  }
  void action();
}

async function runWidget(dryRun: boolean): Promise<WidgetResult> {
  const hours = currentQueryHours();
  exploreWindowHours = hours;
  const s = explore.spec;
  const args: Record<string, unknown> = {
    measure: s.measure,
    dimension: s.dimension,
    ...timeRangeArgument(hours),
    ...(s.granularity ? { granularity: s.granularity } : {}),
    ...(s.filters?.agent ? { agent: s.filters.agent } : {}),
    ...(s.filters?.model ? { model: s.filters.model } : {}),
    ...(s.filters?.tool ? { tool: s.filters.tool } : {}),
    ...(s.filters?.status ? { status: s.filters.status } : {}),
    ...(s.limit ? { limit: s.limit } : {}),
    ...(dryRun ? { dry_run: true } : {}),
  };
  if (embedded && appBridge) {
    // #13(r9): host calls cannot be cancelled — bound them to one in flight
    if (embeddedWidgetBusy) throw new Error("A widget request is already running — wait for it to settle");
    embeddedWidgetBusy = true;
    try {
      const result: any = await appBridge.callServerTool({ name: "query_widget", arguments: args });
      const err = toolResultError(result);
      if (err) throw new Error(err);
      const data = result?.structuredContent?.data;
      if (!data?.spec) throw new Error("no widget data in tool result");
      return data as WidgetResult;
    } finally {
      // #7(r10): hold the dispatcher until the queued LATEST action fires
      if (embeddedWidgetQueued) {
        const next = embeddedWidgetQueued;
        embeddedWidgetQueued = null;
        setTimeout(() => {
          embeddedWidgetBusy = false;
          const latest = embeddedWidgetQueued ?? next;
          embeddedWidgetQueued = null;
          if (latest.epoch !== exploreOpSeq) return; // #4(r11): intent moved on
          void latest.action();
        }, 0);
      } else {
        embeddedWidgetBusy = false;
      }
    }
  }
  if (location.protocol.startsWith("http")) {
    widgetAbort?.abort();
    const abort = new AbortController();
    widgetAbort = abort;
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(args)) q.set(k, k === "dry_run" ? "1" : String(v));
    const res = await fetch(`api/widget?${q}`, { headers: authHeaders(), signal: abort.signal });
    const body: any = await res.json().catch(() => null);
    if (!res.ok) throw new HttpError(body?.error ?? `HTTP ${res.status}`, res.status, res.headers?.get?.("retry-after") ?? null);
    return body.data as WidgetResult;
  }
  const mockHours = hours ?? currentHours();
  const end = new Date();
  const start = new Date(end.getTime() - mockHours * 3_600_000);
  const result = mockWidget({ ...s, granularity: s.granularity ?? (mockHours <= 72 ? "hour" : "day") }, start, end);
  return dryRun ? { ...result, rows: [], dry_run: true, estimated_bytes: 12_345_678 } : result;
}

function exploreSelect(
  label: string,
  options: Array<{ value: string; label: string }>,
  value: string,
  onChange: (v: string) => void,
): HTMLElement {
  const wrap = el("label", "explore-field");
  wrap.appendChild(el("span", undefined, label));
  const sel = el("select");
  for (const o of options) {
    const opt = el("option", undefined, o.label);
    opt.value = o.value;
    sel.appendChild(opt);
  }
  sel.value = value;
  sel.addEventListener("change", () => onChange(sel.value));
  wrap.appendChild(sel);
  return wrap;
}

function renderExplore(d: DashboardData | null, main: HTMLElement): void {
  const s = explore.spec;
  const form = chartCard("Custom widget", "measure × dimension × filters — every query is parameterized and budget-capped", []);
  const controls = el("div", "explore-form");

  controls.appendChild(
    exploreSelect("Measure", Object.entries(WIDGET_MEASURES).map(([value, m]) => ({ value, label: m.label })), s.measure, (v) => {
      s.measure = v;
      // #1(r19): the new measure's population may not support the current
      // dimension or filters — reset them instead of building a doomed spec
      const compat = WIDGET_MEASURES[v];
      if (compat && !compat.dimensions.includes(s.dimension)) s.dimension = compat.dimensions[0];
      if (compat && s.filters) {
        for (const key of Object.keys(s.filters)) {
          if (!compat.filters.includes(key)) delete (s.filters as Record<string, unknown>)[key];
        }
      }
      exploreSpecChanged();
      renderView();
    }),
  );
  const measureCompat = WIDGET_MEASURES[s.measure];
  controls.appendChild(
    exploreSelect(
      "Dimension",
      Object.entries(WIDGET_DIMENSIONS)
        .filter(([value]) => !measureCompat || measureCompat.dimensions.includes(value))
        .map(([value, m]) => ({ value, label: m.label })),
      s.dimension,
      (v) => {
        s.dimension = v;
        exploreSpecChanged();
        renderView();
      },
    ),
  );
  if (s.dimension === "time") {
    controls.appendChild(
      exploreSelect(
        "Granularity",
        [
          { value: "", label: "Auto" },
          { value: "hour", label: "Hourly" },
          { value: "day", label: "Daily" },
        ],
        s.granularity ?? "",
        (v) => {
          s.granularity = v === "hour" || v === "day" ? v : undefined;
          exploreSpecChanged();
          renderView();
        },
      ),
    );
  }
  const opt = (vals: Array<string | null | undefined>): Array<{ value: string; label: string }> => [
    { value: "", label: "Any" },
    ...[...new Set(vals.filter((v): v is string => !!v))].map((v) => ({ value: v, label: v })),
  ];
  // #5(r20): only the filters this measure's population supports are shown
  const filterAllowed = (k: string): boolean => !measureCompat || measureCompat.filters.includes(k);
  if (filterAllowed("agent"))
  controls.appendChild(
    exploreSelect("Agent", opt([...(d?.agentsList ?? []), s.filters?.agent]), s.filters?.agent ?? "", (v) => {
      s.filters = { ...s.filters, agent: v || undefined };
      exploreSpecChanged();
      renderView();
    }),
  );
  if (filterAllowed("model"))
  controls.appendChild(
    exploreSelect("Model", opt((d?.modelComparison ?? []).map((m) => m.model_id)), s.filters?.model ?? "", (v) => {
      s.filters = { ...s.filters, model: v || undefined };
      exploreSpecChanged();
      renderView();
    }),
  );
  if (filterAllowed("tool"))
  controls.appendChild(
    exploreSelect("Tool", opt((d?.toolStats ?? []).map((t) => t.tool_name)), s.filters?.tool ?? "", (v) => {
      s.filters = { ...s.filters, tool: v || undefined };
      exploreSpecChanged();
      renderView();
    }),
  );
  if (filterAllowed("status"))
  controls.appendChild(
    exploreSelect(
      "Status",
      [
        { value: "", label: "Any" },
        { value: "OK", label: "OK" },
        { value: "ERROR", label: "Error" },
      ],
      s.filters?.status ?? "",
      (v) => {
        s.filters = { ...s.filters, status: v === "OK" || v === "ERROR" ? v : undefined };
        exploreSpecChanged();
        renderView();
      },
    ),
  );
  form.body.appendChild(controls);

  const actions = el("div", "explore-actions");
  const estimateBtn = el("button", "trace-close", "Estimate scan");
  estimateBtn.addEventListener("click", () => dispatchWidgetAction(async () => {
    const op = ++exploreOpSeq;
    const reqEpoch = authState.authEpoch;
    explore.note = "Estimating…";
    renderView();
    try {
      const r = await runWidget(true);
      if (op !== exploreOpSeq) return; // superseded
      explore.estimate = r.estimated_bytes ?? null;
      if (r.window?.start && r.window?.end) {
        adoptWidgetWindow(r.window);
        exploreWindowHours = currentHours();
      }
      syncHash();
      explore.note = "";
    } catch (e) {
      if (op !== exploreOpSeq || (e instanceof DOMException && e.name === "AbortError")) return;
      const handled = handleStandaloneSecondaryAuthError(e, reqEpoch);
      if (handled.stale) {
        explore.note = "Session updated — click Estimate scan to retry.";
      } else if (handled.loginOpened) {
        explore.note = "";
        return;
      } else {
        explore.note = `Estimate failed: ${handled.message}`;
      }
    }
    renderView();
  }));
  const runBtn = el("button", "run-btn", "Run query");
  runBtn.addEventListener("click", () => dispatchWidgetAction(async () => {
    const op = ++exploreOpSeq;
    const reqEpoch = authState.authEpoch;
    explore.note = "Running…";
    renderView();
    try {
      const result = await runWidget(false);
      if (op !== exploreOpSeq) return; // superseded
      explore.result = result;
      if (result.window?.start && result.window?.end) {
        adoptWidgetWindow(result.window);
        exploreWindowHours = currentHours();
      }
      syncHash();
      explore.note = "";
    } catch (e) {
      if (op !== exploreOpSeq || (e instanceof DOMException && e.name === "AbortError")) return;
      const handled = handleStandaloneSecondaryAuthError(e, reqEpoch);
      if (handled.stale) {
        explore.note = "Session updated — click Run query to retry.";
      } else if (handled.loginOpened) {
        explore.note = "";
        return;
      } else {
        explore.note = `Query failed: ${handled.message}`;
      }
    }
    renderView();
  }));
  const copyBtn = el("button", "link-btn", "Copy widget JSON");
  copyBtn.addEventListener("click", () => {
    // the copied shape IS the query_widget / render_widget tool-argument shape,
    // so it can be replayed directly by any MCP client
    const args = {
      measure: s.measure,
      dimension: s.dimension,
      ...timeRangeArgument(currentQueryHours()),
      ...(s.granularity ? { granularity: s.granularity } : {}),
      ...(s.filters?.agent ? { agent: s.filters.agent } : {}),
      ...(s.filters?.model ? { model: s.filters.model } : {}),
      ...(s.filters?.tool ? { tool: s.filters.tool } : {}),
      ...(s.filters?.status ? { status: s.filters.status } : {}),
      ...(s.limit ? { limit: s.limit } : {}),
    };
    void navigator.clipboard?.writeText(JSON.stringify(args, null, 2));
    explore.note = "Copied as query_widget tool arguments";
    renderView();
  });
  actions.appendChild(estimateBtn);
  actions.appendChild(runBtn);
  actions.appendChild(copyBtn);
  if (explore.estimate != null) {
    actions.appendChild(el("span", "sub", `~${(explore.estimate / 1e6).toFixed(1)} MB scan`));
  }
  if (explore.note) actions.appendChild(el("span", "sub", explore.note));
  form.body.appendChild(actions);
  main.appendChild(form.card);

  const r = explore.result;
  if (!r) return;
  const fmt = widgetValueFmt(r.spec.measure);
  const title = `${WIDGET_MEASURES[r.spec.measure]?.label ?? r.spec.measure} by ${WIDGET_DIMENSIONS[r.spec.dimension]?.label ?? r.spec.dimension}`;
  const gran: "hour" | "day" = r.spec.granularity ?? "day";
  const resultHours = r.window?.start && r.window?.end
    ? Math.round((Date.parse(r.window.end) - Date.parse(r.window.start)) / 3_600_000)
    : null;
  const captions = [
    resultHours != null && resultHours > 0 ? `Window: ${windowScopeText(resultHours)}` : null,
    r.bytes_processed != null ? `${(r.bytes_processed / 1e6).toFixed(1)} MB scanned` : null,
  ].filter((caption): caption is string => caption != null);
  const chart = chartCard(title, captions.length ? captions.join(" · ") : null, [], "full", {
    filename: "widget.csv",
    get: () => ({
      head: [r.spec.dimension, r.spec.measure],
      rows: r.rows.map((row) => [row.dim ?? "", String(row.value ?? "")]),
    }),
  });
  main.appendChild(chart.card);
  if (r.spec.dimension === "time") {
    lineChart(
      chart.body,
      r.rows.map((row) => ({ ts: row.dim ?? "" }) as TimeBucket),
      [{ name: title, cssVar: "--s1", values: r.rows.map((row) => row.value) }],
      { yFmt: fmt, granularity: gran, ariaLabel: title, areaFirst: true },
    );
  } else {
    const max = Math.max(1, ...r.rows.map((row) => row.value ?? 0));
    void max;
    hBars(
      chart.body,
      r.rows.slice(0, 20).map((row) => ({
        label: row.dim ?? "(null)",
        segs: [{ cssVar: "--s1", value: row.value ?? 0 }],
        display: fmt(row.value),
        tooltipTitle: row.dim ?? "(null)",
        tooltipRows: [{ name: r.spec.measure, value: fmt(row.value), cssVar: "--s1" }],
      })),
    );
  }
  chart.card.appendChild(
    dataTable({
      head: [WIDGET_DIMENSIONS[r.spec.dimension]?.label ?? r.spec.dimension, WIDGET_MEASURES[r.spec.measure]?.label ?? r.spec.measure],
      rows: r.rows.map((row) => [row.dim && r.spec.dimension === "time" ? bucketLabel(row.dim, gran) : (row.dim ?? "(null)"), fmt(row.value)]),
    }),
  );
}

// ---------------------------------------------------------------- ask view
// The conversation layer: natural-language questions answered by BigQuery
// Conversational Analytics server-side — works with no MCP host at all.

const askState: { exchanges: AskResult[]; pending: string | null; note: string; draft: string } = {
  exchanges: [],
  pending: null,
  note: "",
  draft: "", // survives re-renders so a background refresh never eats typing
};

// #5(r5/r6): an Ask answer computed under old filters must not publish under
// new ones — and the obsolete request itself is CANCELLED, so the input is
// never blocked waiting for work whose answer would be discarded anyway.
let askGen = 0;
let askOp = 0;
let askAbort: AbortController | null = null;
// #4(r7): host tool calls cannot be cancelled, so embedded Ask is
// single-flight — one in-flight question, and only the LATEST replacement
// queues. The server's 3 Ask slots can never be filled by one abandoned UI.
let embeddedAskBusy = false;
// #4(r11): queued questions carry the scope generation they were asked under
let embeddedAskQueued: { q: string; gen: number } | null = null;

function invalidateAskScope(): void {
  askGen++;
  askAbort?.abort(); // stop the obsolete HTTP request outright
  embeddedAskQueued = null; // #4(r11): a queued question belongs to the old scope
  if (askState.pending) {
    askState.pending = null; // unblock the input immediately
    askState.note = "Analysis cancelled — the filters changed.";
  }
}

async function submitQuestion(question: string): Promise<void> {
  const q = question.trim();
  if (!q) return;
  if (embedded && embeddedAskBusy) {
    embeddedAskQueued = { q, gen: askGen }; // latest replacement only
    askState.note = "Queued — will run when the current analysis settles (host calls cannot be cancelled).";
    renderView();
    return;
  }
  if (askState.pending) return;
  askState.pending = q;
  askState.note = "";
  renderView();
  // #5: the answer must match the filters on screen; stale completions are dropped
  const gen = askGen;
  const op = ++askOp;
  const reqEpoch = authState.authEpoch;
  const abort = new AbortController();
  askAbort = abort;
  const activeAgent = currentAgent(); // #1(r24): pending share-link agent included
  const hours = currentQueryHours();
  const scope = { ...timeRangeArgument(hours), ...(activeAgent ? { agent: activeAgent } : {}) };
  const scopeLabel = `${hours == null ? "server default" : `last ${hours}h`}${scope.agent ? ` · agent ${scope.agent}` : ""}`;
  try {
    let result: AskResult;
    const history = askState.exchanges.slice(-3).map((e) => ({ question: e.question, answer: e.answer }));
    if (embedded && appBridge) {
      embeddedAskBusy = true;
      try {
        const r: any = await appBridge.callServerTool({ name: "ask_data", arguments: { question: q, history, ...scope } });
        const err = toolResultError(r);
        if (err) throw new Error(err);
        const d = r?.structuredContent?.data;
        if (!d?.answer) throw new Error("no answer in tool result");
        result = d as AskResult;
      } finally {
        if (embeddedAskQueued) {
          // #7(r8): keep the dispatcher reserved across the dequeue gap, and
          // dispatch whatever is LATEST at fire time — a question submitted in
          // the gap replaces the queued one instead of being overtaken by it
          const next = embeddedAskQueued;
          embeddedAskQueued = null;
          setTimeout(() => {
            embeddedAskBusy = false;
            const latest = embeddedAskQueued ?? next;
            embeddedAskQueued = null;
            if (latest.gen !== askGen) return; // #4(r11): scope moved on
            void submitQuestion(latest.q);
          }, 0);
        } else {
          embeddedAskBusy = false;
        }
      }
    } else if (location.protocol.startsWith("http")) {
      const res = await fetch("api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders() },
        body: JSON.stringify({ question: q, history, ...scope }),
        signal: abort.signal,
      });
      const body: any = await res.json().catch(() => null);
      if (!res.ok) throw new HttpError(body?.error ?? `HTTP ${res.status}`, res.status, res.headers?.get?.("retry-after") ?? null);
      result = body.data as AskResult;
    } else {
      await new Promise((r) => setTimeout(r, 600));
      // #5(r8): the sample must reflect the labeled scope, even from file://
      const end = new Date();
      const start = new Date(end.getTime() - (hours ?? currentHours()) * 3_600_000);
      result = mockAsk(q, {
        startIso: start.toISOString(),
        endIso: end.toISOString(),
        ...(scope.agent ? { agent: scope.agent } : {}),
      });
    }
    if (gen !== askGen) {
      askState.note = "Answer discarded — the filters changed while it was being computed.";
    } else {
      askState.exchanges.push({ ...result, question: `${result.question}  (${scopeLabel})` });
    }
  } catch (e) {
    if (e instanceof DOMException && e.name === "AbortError") return; // cancelled by a scope change
    if (gen === askGen) {
      const handled = handleStandaloneSecondaryAuthError(e, reqEpoch);
      if (handled.stale) {
        askState.note = "Session updated — retry your question.";
      } else {
        askState.note = handled.loginOpened ? "" : `Ask failed: ${handled.message}`;
      }
    }
  } finally {
    // #5(r6): only this operation may clear pending — a stale finally must
    // never clobber a newer question's state
    if (op === askOp && askState.pending === q) askState.pending = null;
    renderView();
  }
}

function renderAsk(d: DashboardData | null, main: HTMLElement): void {
  void d;
  const form = chartCard(
    "Ask your agent data",
    "natural language → SQL → answer, via BigQuery Conversational Analytics (no MCP host needed)",
    [],
  );
  const row = el("div", "ask-row");
  const input = el("input", "ask-input") as HTMLInputElement;
  input.type = "text";
  input.placeholder = "e.g. Which tool has the highest failure rate, and is it getting worse week over week?";
  input.setAttribute("aria-label", "Question about the agent_events table");
  input.disabled = !!askState.pending;
  input.value = askState.draft;
  input.addEventListener("input", () => {
    askState.draft = input.value;
  });
  const btn = el("button", "run-btn", askState.pending ? "Analyzing…" : "Ask");
  btn.disabled = !!askState.pending;
  const go = (): void => {
    const q = input.value;
    askState.draft = "";
    input.value = "";
    void submitQuestion(q);
  };
  btn.addEventListener("click", go);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") go();
  });
  row.appendChild(input);
  row.appendChild(btn);
  form.body.appendChild(row);
  if (askState.pending) {
    form.body.appendChild(el("div", "sub", `Analyzing "${askState.pending}" — BQ Conversational Analytics plans and runs SQL, ~30–60 s…`));
  }
  if (askState.note) form.body.appendChild(el("div", "empty error", askState.note));
  if (!askState.exchanges.length && !askState.pending) {
    const hints = el("div", "ask-hints");
    for (const h of [
      "Which tool has the highest failure rate?",
      "How many tokens did each model use per day last month?",
      "Which agent is slowest at p95, and why?",
    ]) {
      const chip = el("button", "chip-btn", h);
      chip.addEventListener("click", () => void submitQuestion(h));
      hints.appendChild(chip);
    }
    form.body.appendChild(hints);
  }
  main.appendChild(form.card);

  for (const ex of [...askState.exchanges].reverse()) {
    main.appendChild(renderAskExchangeCard(ex, (f) => void submitQuestion(f)));
  }
}

// ---------------------------------------------------------------- app state

// ------------------------------------------------------------ trace explorer
// Recent traces in the current scope, newest first — click a row to dive into
// its waterfall. Same publication rules as everything else: a scope change
// revokes in-flight results, and embedded host calls are single-flight.
const tracesState: { rows: TraceListRow[] | null; loading: boolean; error: string | null; key: string; errorsOnly: boolean } = {
  rows: null,
  loading: false,
  error: null,
  key: "",
  errorsOnly: false,
};
let tracesGen = 0;
let tracesAbort: AbortController | null = null;
let embeddedTracesBusy = false;
let tracesRequest: { key: string } | null = null;

function traceListKey(hours: number | "server-default", agent: string, errorsOnly: boolean): string {
  return `${hours}|${agent}|${errorsOnly}`;
}

function tracesKey(): string {
  return traceListKey(currentQueryHours() ?? SERVER_DEFAULT_VALUE, currentAgent(), tracesState.errorsOnly);
}

function restampServerDefaultTraces(previousAgent: string, hours: number, nextAgent: string): void {
  if (previousAgent !== nextAgent) return;
  const previousKey = traceListKey(SERVER_DEFAULT_VALUE, previousAgent, tracesState.errorsOnly);
  const nextKey = traceListKey(hours, nextAgent, tracesState.errorsOnly);
  if (
    tracesState.key === previousKey &&
    tracesState.rows !== null &&
    tracesState.error === null
  ) tracesState.key = nextKey;
  if (tracesRequest?.key === previousKey) tracesRequest.key = nextKey;
}

async function fetchTracesList(force = false, staleRetried = false): Promise<void> {
  const key = tracesKey();
  if (tracesState.loading || (tracesState.rows && tracesState.key === key)) return;
  // #1(r13): a failure for the CURRENT scope is terminal — no automatic
  // same-scope retry. Only an explicit Retry, a scope change, or a queued
  // key mismatch may issue another request.
  if (!force && tracesState.error && tracesState.key === key) return;
  if (embedded && embeddedTracesBusy) return; // the settle path re-checks the key
  const gen = ++tracesGen;
  const reqEpoch = authState.authEpoch;
  let retryAfterStale = false;
  const request = { key };
  tracesRequest = request;
  tracesState.loading = true;
  tracesState.error = null;
  // P2(r19): NO synchronous renderView here — this function is called from
  // renderTraces DURING a render pass, and a nested render appended a second
  // explorer card before the first one mounted. Callers outside a render
  // pass repaint themselves; the settle path repaints on completion.
  try {
    let rows: TraceListRow[];
    const hours = currentQueryHours();
    const agent = currentAgent() || undefined; // #1(r24): pending scope included
    if (embedded && appBridge) {
      embeddedTracesBusy = true;
      try {
        const r: any = await appBridge.callServerTool({
          name: "list_traces",
          arguments: {
            ...timeRangeArgument(hours),
            errors_only: tracesState.errorsOnly,
            ...(agent ? { agent } : {}),
          },
        });
        // #636: surface MCP tool errors and malformed payloads via the Retry
        // banner instead of defaulting to [] ("No traces in this window").
        rows = extractTraceListRows(r);
      } finally {
        embeddedTracesBusy = false;
        // #2(r14): this settle is the ONLY wake-up there is — if the scope
        // moved while this uncancellable call was in flight, its generation
        // went stale and the outer refetch guard will never run, so dispatch
        // the CURRENT key from here. `loading` is true only when this
        // generation is still current (the outer finally owns that case),
        // and same-scope failures stay terminal because an error stamps its
        // own key into tracesState.key.
        if (!tracesState.loading || gen !== tracesGen) {
          if (currentView === "traces" && tracesKey() !== tracesState.key) {
            setTimeout(() => void fetchTracesList(), 0);
          }
        }
      }
    } else if (location.protocol.startsWith("http")) {
      tracesAbort?.abort();
      const abort = new AbortController();
      tracesAbort = abort;
      const q = new URLSearchParams({
        ...(hours == null ? {} : { time_range_hours: String(hours) }),
        ...(tracesState.errorsOnly ? { errors_only: "1" } : {}),
        ...(agent ? { agent } : {}),
      });
      const res = await fetch(`api/traces?${q}`, { headers: authHeaders(), signal: abort.signal });
      const body: any = await res.json().catch(() => null);
      if (!res.ok) throw new HttpError(body?.error ?? `HTTP ${res.status}`, res.status, res.headers?.get?.("retry-after") ?? null);
      rows = validateTraceListRows(body?.data);
    } else {
      rows = mockTracesList(currentHours(), tracesState.errorsOnly, agent);
    }
    if (gen !== tracesGen) return; // superseded by a newer scope
    const wasGated = authState.authRequired;
    if (wasGated) {
      loginDraft = "";
      panelsCached = data != null;
    }
    applyStandaloneDashboardSuccess(authState);
    tracesState.rows = rows;
    tracesState.key = request.key;
    if (wasGated && !embedded && inflightAgent === undefined) void refresh();
  } catch (e) {
    if (gen !== tracesGen || (e instanceof DOMException && e.name === "AbortError")) return;
    const handled = handleStandaloneSecondaryAuthError(e, reqEpoch);
    if (handled.stale) {
      if (!staleRetried) {
        tracesState.error = null;
        retryAfterStale = true;
      } else {
        tracesState.error = "Session updated — click Retry to reload traces.";
        tracesState.rows = null;
        tracesState.key = request.key;
      }
      return;
    }
    if (handled.loginOpened) {
      tracesState.error = null;
      return;
    }
    tracesState.error = handled.message;
    tracesState.rows = null;
    tracesState.key = request.key; // #1(r13): the error ANSWERS this key — it must not refetch itself
  } finally {
    if (tracesRequest === request) tracesRequest = null;
    if (gen === tracesGen) {
      tracesState.loading = false;
      if (retryAfterStale && currentView === "traces") {
        void fetchTracesList(true, true);
        renderView();
        return;
      }
      renderView();
      // an embedded fetch cannot be cancelled — refetch ONLY when the scope
      // moved while this request ran (#1-r13: never on a same-scope failure)
      if (tracesKey() !== request.key && currentView === "traces") void fetchTracesList();
    }
  }
}

function formatWindowLabel(hours: number | null): string {
  if (hours == null) return "Server default";
  return windowScopeText(hours);
}

// A payload can hold null or a number here, which Date would coerce to a date.
function timestampMs(value: unknown): number {
  return typeof value === "string" ? Date.parse(value) : Number.NaN;
}

function dashboardWindowHours(d: DashboardData): number | null {
  const hours = Math.round((timestampMs(d.meta.end) - timestampMs(d.meta.start)) / 3_600_000);
  return Number.isInteger(hours) && hours > 0 ? hours : null;
}

function dashboardScopeStale(): boolean {
  if (!data) return false;
  const dataHours = dashboardWindowHours(data);
  const dataAgent = data.meta.agent ?? "";
  return dataHours == null || currentQueryHours() !== dataHours || currentAgent() !== dataAgent;
}

function renderTraces(_d: DashboardData | null, main: HTMLElement): void {
  const reqHours = currentQueryHours();
  const reqAgent = currentAgent();
  const tracesScope = reqAgent
    ? `${formatWindowLabel(reqHours)} · agent: ${reqAgent}`
    : formatWindowLabel(reqHours);
  const { card, body } = chartCard(
    "Trace explorer",
    `${tracesScope} — recent traces, newest first · click one to open its waterfall, then click spans to expand`,
    [],
  );
  card.classList.add("span-full");

  const controls = el("div", "explore-actions");
  const toggle = el("label", "wf-errors-toggle");
  const cb = el("input") as HTMLInputElement;
  cb.type = "checkbox";
  cb.checked = tracesState.errorsOnly;
  cb.addEventListener("change", () => {
    tracesState.errorsOnly = cb.checked;
    tracesState.rows = null; // different question — refetch
    void fetchTracesList();
    renderView(); // paint the loading state (event handler, not a render pass)
  });
  toggle.appendChild(cb);
  toggle.appendChild(document.createTextNode(" errors only"));
  controls.appendChild(toggle);
  body.appendChild(controls);

  if (tracesState.error && tracesState.key === tracesKey()) {
    const errBox = el("div", "empty error", `Trace list failed: ${tracesState.error} `);
    const retry = el("button", "trace-close", "Retry");
    retry.addEventListener("click", () => {
      tracesState.error = null;
      void fetchTracesList(true); // #1(r13): retry is EXPLICIT
      renderView(); // paint the loading state
    });
    errBox.appendChild(retry);
    body.appendChild(errBox);
  } else if (!tracesState.rows || tracesState.key !== tracesKey()) {
    body.appendChild(el("div", "empty", "Loading traces…"));
    void fetchTracesList();
  } else if (!tracesState.rows.length) {
    body.appendChild(el("div", "empty", tracesState.errorsOnly ? "No traces with errors in this window." : "No traces in this window."));
  } else {
    table(body, [
      {
        label: "Trace",
        get: (r: TraceListRow) => (typeof r.trace_id === "string" ? r.trace_id : ""),
        cell: (r: TraceListRow) => {
          const id = typeof r.trace_id === "string" ? r.trace_id : "";
          const b = el("button", "link-btn", id.slice(0, 12) + (id.length > 12 ? "…" : ""));
          b.title = id;
          b.addEventListener("click", () => void showTrace(id));
          return b;
        },
      },
      {
        label: "Started (UTC)",
        get: (r: TraceListRow) =>
          typeof r.start_ts === "string" ? r.start_ts.replace("T", " ").replace(/\.\d+Z$|Z$/, "") : "—",
      },
      { label: "Duration", get: (r: TraceListRow) => fmtMs(r.duration_ms) },
      { label: "Events", get: (r: TraceListRow) => fmtInt(r.events) },
      {
        label: "Errors",
        get: (r: TraceListRow) => fmtInt(r.error_events),
        cell: (r: TraceListRow) => el("span", r.error_events > 0 ? "err-count" : undefined, fmtInt(r.error_events)),
      },
      { label: "Agents", get: (r: TraceListRow) => r.agents ?? "—" },
    ], tracesState.rows);
  }
  main.appendChild(card);
}

const VIEWS = [
  { id: "overview", label: "Overview", render: renderOverview },
  { id: "ask", label: "Ask", render: renderAsk as (d: DashboardData, main: HTMLElement) => void },
  { id: "latency", label: "Latency", render: renderLatency },
  { id: "tokens", label: "Tokens", render: renderTokens },
  { id: "tools", label: "Tools", render: renderTools },
  { id: "cost", label: "Cost", render: renderCost },
  { id: "agents", label: "Agents", render: renderAgents },
  { id: "traces", label: "Traces", render: renderTraces as (d: DashboardData, main: HTMLElement) => void },
  { id: "explore", label: "Explore", render: renderExplore as (d: DashboardData, main: HTMLElement) => void },
] as const;

const mainEl = document.getElementById("view") as HTMLElement;
const tabsEl = document.getElementById("tabs") as HTMLElement;
const scopeEl = document.getElementById("scope-note") as HTMLElement;
const statusEl = document.getElementById("status-note") as HTMLElement;
const rangeEl = document.getElementById("f-range") as HTMLSelectElement;
const agentEl = document.getElementById("f-agent") as HTMLSelectElement;
const pulseWrapEl = document.getElementById("pulse-wrap") as HTMLElement;
const pulseEl = document.getElementById("pulse") as HTMLElement;
const footEl = document.getElementById("foot-note") as HTMLElement;
const footerEl = footEl.parentElement!;

// Signature element: a slim pulse of event volume that keeps
// fleet context on screen whichever tab is open.
function renderPulse(d: DashboardData): void {
  pulseEl.replaceChildren();
  const ts = d.timeseries;
  if (ts.length < 2) {
    pulseWrapEl.hidden = true;
    return;
  }
  pulseWrapEl.hidden = false;
  const W = Math.max(280, pulseEl.clientWidth || 800);
  const H = 46;
  const top = 14;
  const bottom = 4;
  const ph = H - top - bottom;
  const n = ts.length;
  const max = Math.max(1, ...ts.map((b) => b.events));
  const x = (i: number) => (i / (n - 1)) * W;
  const y = (v: number) => top + ph - (v / max) * ph;
  const svg = svgEl("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Event volume over the selected window" });

  let d1 = "";
  ts.forEach((b, i) => {
    d1 += `${i ? "L" : "M"}${x(i).toFixed(1)},${y(b.events).toFixed(1)}`;
  });
  const wash = svgEl("path", { d: `${d1}L${W},${H - bottom}L0,${H - bottom}Z` });
  wash.style.fill = "var(--wash)";
  svg.appendChild(wash);
  const line = svgEl("path", { d: d1, fill: "none", "stroke-width": 1.5, "stroke-linejoin": "round" });
  line.style.stroke = "var(--s1)";
  svg.appendChild(line);
  // mark only buckets whose error rate is clearly above the window's norm
  const totalEv = ts.reduce((a, b) => a + b.events, 0);
  const avgRate = totalEv ? ts.reduce((a, b) => a + b.errors, 0) / totalEv : 0;
  const threshold = Math.max(0.01, avgRate * 1.5);
  ts.forEach((b, i) => {
    if (b.events > 0 && b.errors / b.events > threshold) {
      const dot = svgEl("circle", { cx: x(i), cy: y(b.events), r: 2.4 });
      dot.style.fill = "var(--s8)";
      svg.appendChild(dot);
    }
  });

  const overlay = svgEl("rect", { x: 0, y: 0, width: W, height: H, fill: "transparent" });
  overlay.addEventListener("pointermove", (e) => {
    const rect = svg.getBoundingClientRect();
    const i = Math.max(0, Math.min(n - 1, Math.round(((e.clientX - rect.left) / rect.width) * (n - 1))));
    showTooltip(
      bucketLabel(ts[i].ts, d.meta.granularity),
      [
        { name: "events", value: fmtInt(ts[i].events), cssVar: "--s1" },
        { name: "errors", value: fmtInt(ts[i].errors), cssVar: "--s8" },
      ],
      e.clientX,
      e.clientY,
    );
  });
  overlay.addEventListener("pointerleave", hideTooltip);
  svg.appendChild(overlay);
  pulseEl.appendChild(svg);
  const details = statefulDetails("data-table pulse-data", "Show data", "pulse:data");
  const scroll = el("div", "table-scroll");
  const t = el("table");
  const thead = el("thead");
  const hr = el("tr");
  ["Bucket", "Events", "Errors"].forEach((h) => hr.appendChild(el("th", undefined, h)));
  thead.appendChild(hr);
  t.appendChild(thead);
  const tbody = el("tbody");
  ts.forEach((b) => {
    const tr = el("tr");
    [bucketLabel(b.ts, d.meta.granularity), fmtInt(b.events), fmtInt(b.errors)].forEach((c) =>
      tr.appendChild(el("td", undefined, c)),
    );
    tbody.appendChild(tr);
  });
  t.appendChild(tbody);
  scroll.appendChild(t);
  details.appendChild(scroll);
  pulseEl.appendChild(details);
}

let data: DashboardData | null = null;
const initialView = VIEWS.find((v) => v.id === HASH_STATE.view)?.id;
let currentView: (typeof VIEWS)[number]["id"] = initialView ?? "overview";
const embedded = window.parent !== window;
if (embedded) selectRangeHours(currentHours());
// Token sign-in & pending share-link/host agent state (#17, #636).
const authState: StandaloneAuthState = {
  authRequired: false,
  authPromptNote: "",
  pendingAgent: HASH_STATE.agent && HASH_STATE.agent.length <= 200 ? HASH_STATE.agent : undefined,
  authEpoch: 0,
};
setAgentSelectOptions(agentEl, [], authState.pendingAgent ?? "");

function handleStandaloneSecondaryAuthError(
  e: unknown,
  reqEpoch: number,
): { loginOpened: boolean; stale: boolean; message: string } {
  const detail = e instanceof Error ? e.message : String(e);
  if (embedded) return { loginOpened: false, stale: false, message: detail };
  const status = e instanceof HttpError ? e.status : null;
  const retryAfter = e instanceof HttpError ? e.retryAfter : null;
  const outcome = classifyStandaloneAuthFailure(status, detail, retryAfter, data != null);
  if ((outcome.action === "login" || outcome.action === "banner") && !canOpenLoginPromptForEpoch(authState, reqEpoch)) {
    return { loginOpened: false, stale: true, message: "" };
  }
  if (status === 429 && isAuthThrottleMessage(detail)) {
    recordAuthThrottle(authState, detail, retryAfter);
  }
  if (outcome.action === "login") {
    renderLoginPrompt(outcome.note);
    return { loginOpened: true, stale: false, message: "" };
  }
  if (outcome.action === "banner") {
    return { loginOpened: false, stale: false, message: authFailureNote(429, detail, retryAfter) };
  }
  return { loginOpened: false, stale: false, message: detail };
}

function resetStandaloneInflightAfterLogin(): void {
  clearTimeout(refreshDebounce);
  tracesGen++;
  tracesAbort?.abort();
  tracesRequest = null;
  tracesState.loading = false;
  tracesState.error = null;
  tracesState.key = "";
  exploreOpSeq++;
  widgetAbort?.abort();
  if (explore.note === "Estimating…" || explore.note === "Running…") explore.note = "";
  askGen++;
  askAbort?.abort();
  if (askState.pending) askState.pending = null;
  traceGen++;
  traceAbort?.abort();
  if (traceCard && !traceCard.events && !traceCard.error) traceCard = null;
}

function knownAgentOptions(): string[] {
  return [...agentEl.options].filter((o) => !o.dataset?.pendingAgent).map((o) => o.value);
}

let syncingHash = false;
function syncHash(): void {
  if (embedded) return; // hash state is for shareable browser URLs
  const q = new URLSearchParams();
  q.set("view", currentView);
  // Before the first dashboard response, do not turn the unresolved server
  // default into an explicit share-link scope. Non-preset effective windows
  // are also omitted because a fresh page cannot reconstruct that option.
  const shareRange =
    standaloneQueryHours() != null && effectiveHours == null && isPresetRange(rangeEl.value) ? rangeEl.value : "";
  if (shareRange) q.set("range", shareRange);
  const activeAgent = currentAgent();
  if (activeAgent) q.set("agent", activeAgent);
  syncingHash = true;
  history.replaceState(null, "", `#${q}`);
  syncingHash = false;
}

// #4(r22): hash state applies on NAVIGATION too, not only at startup — a
// pasted fragment or back/forward switches the view and re-scopes once,
// without a reload. Only validated values apply; self-written hashes are
// ignored via the syncingHash guard.
window.addEventListener("hashchange", () => {
  if (embedded || syncingHash) return;
  const state = parseHashState();
  let scopeChanged = false;
  const view = VIEWS.find((v) => v.id === state.view)?.id;
  if (view && view !== currentView) {
    traceFocus = false;
    currentView = view;
  }
  if (Object.prototype.hasOwnProperty.call(state, "range")) {
    if (state.range && state.range !== SERVER_DEFAULT_VALUE && isPresetRange(state.range)) {
      const unresolvedPlaceholder = rangeEl.value === SERVER_DEFAULT_VALUE && !rangeTouched;
      clearServerDefaultOption();
      if (state.range !== String(currentHours()) || unresolvedPlaceholder || effectiveHours != null) {
        rangeEl.value = state.range;
        rangeTouched = true;
        effectiveHours = null;
        scopeChanged = true;
      }
    }
  } else if (!embedded && location.protocol.startsWith("http") && rangeTouched) {
    ensureServerDefaultOption();
    rangeTouched = false;
    serverWindowLearned = false;
    effectiveHours = null;
    scopeChanged = true;
  }
  const agentUpd = resolveHashAgentUpdate(
    state.agent ?? "",
    currentAgent(),
    knownAgentOptions(),
  );
  if (agentUpd.changed) {
    setAgentSelectOptions(agentEl, data?.agentsList ?? [], agentUpd.selectValue ?? agentUpd.pendingAgent ?? "");
    scopeChanged = true;
  }
  if (authState.authRequired) {
    if (scopeChanged) {
      clearTimeout(refreshDebounce);
      refreshSeq++;
      inflightAbort?.abort();
      inflightAgent = undefined;
      invalidateTrace();
      exploreSpecChanged();
    }
    if (agentUpd.changed || agentUpd.pendingAgent !== undefined) authState.pendingAgent = agentUpd.pendingAgent;
    renderTabs();
    renderView();
    return;
  }
  if (scopeChanged) {
    invalidateTrace();
    scheduleRefresh();
    // AFTER scheduleRefresh: it clears pendingAgent (local-beats-host-push),
    // but a hash navigation IS the newest local intent (including preserving
    // an unchanged unknown #agent=... across a range change before load).
    if (agentUpd.pendingAgent !== undefined) authState.pendingAgent = agentUpd.pendingAgent;
    syncHash();
  }
  renderTabs();
  renderView();
});

function renderTabs(): void {
  tabsEl.replaceChildren();
  for (const v of VIEWS) {
    const b = el("button", undefined, v.label);
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", String(v.id === currentView));
    b.addEventListener("click", () => {
      traceFocus = false; // a tab is an explicit exit from the focused span view
      currentView = v.id;
      renderTabs();
      renderView();
      syncHash();
    });
    tabsEl.appendChild(b);
  }
  // #14: a directly-navigated tab (hash, host push) must be scrolled into view
  const active = tabsEl.querySelector('button[aria-selected="true"]');
  (active as HTMLElement | null)?.scrollIntoView?.({ inline: "nearest", block: "nearest" });
}

// #10(r10)/#7(r11): curated panels only follow time + the GLOBAL agent. When
// Explore carries model/tool/status filters — or an agent differing from the
// global selector — say so persistently, and re-derive it on every render so
// typed filter changes update the notice without waiting for a refresh.
function updateScopeNotice(): void {
  document.getElementById("scope-warn")?.remove();
  const f = explore.spec.filters as Record<string, string | undefined> | undefined;
  const parts: string[] = (["model", "tool", "status"] as const).filter((k) => f?.[k]);
  const globalAgent = currentAgent();
  if (f?.agent && f.agent !== globalAgent) parts.unshift("agent");
  if (!parts.length) return;
  const warn = el("span", "pill warn", `${parts.join(" + ")} filter: Explore only`);
  warn.id = "scope-warn";
  warn.title =
    "Overview/Latency/Tokens/Tools/Cost/Agents panels apply only the time window and the global agent filter.";
  scopeEl.appendChild(warn);
}

function renderScopeHeader(): void {
  scopeEl.replaceChildren();
  if (data) {
    scopeEl.appendChild(el("span", "pill", data.meta.source === "mock" ? "sample data" : data.meta.source));
    updateScopeNotice();
    const dataHours = dashboardWindowHours(data);
    const dataAgent = data.meta.agent ?? "";
    const stale = dashboardScopeStale();
    // an unknown window alone cannot show whether the panels are cached or just arrived
    const cached = !authState.authRequired && (panelsCached || (stale && dataHours != null));
    if (stale || cached) {
      const windowLabel = `${cached ? "cached " : ""}dashboard panels: ${dataHours == null ? "unknown window" : formatWindowLabel(dataHours)}`;
      const panelsLabel = `${windowLabel}${dataAgent ? ` (${dataAgent})` : ""} · by ${data.meta.granularity}`;
      if (currentView === "traces" && !authState.authRequired) {
        const reqLabel = formatWindowLabel(currentQueryHours());
        const reqAgent = currentAgent();
        const tracesPart = reqAgent ? `Traces: ${reqLabel} (${reqAgent})` : `Traces: ${reqLabel}`;
        scopeEl.appendChild(document.createTextNode(`${tracesPart} · ${panelsLabel}`));
      } else {
        scopeEl.appendChild(document.createTextNode(panelsLabel));
      }
    } else {
      scopeEl.appendChild(document.createTextNode(`${formatWindowLabel(dataHours)} · by ${data.meta.granularity}`));
    }
    // data-freshness indicator from the newest event in the window
    if (data.overview.last_event_ts) {
      const ageMs = Date.now() - Date.parse(data.overview.last_event_ts);
      const ageH = ageMs / 3_600_000;
      const badge =
        ageH < 2
          ? el("span", "fresh good", "live")
          : ageH < 48
            ? el("span", "fresh ok", `updated ${Math.round(ageH)}h ago`)
            : el("span", "fresh stale", `data ${Math.round(ageH / 24)}d old`);
      badge.title = `newest event: ${data.overview.last_event_ts}`;
      scopeEl.appendChild(badge);
    }
  } else {
    updateScopeNotice();
    if (currentView === "traces" && !authState.authRequired) {
      const reqLabel = formatWindowLabel(currentQueryHours());
      const reqAgent = currentAgent();
      scopeEl.appendChild(document.createTextNode(reqAgent ? `Traces: ${reqLabel} (${reqAgent})` : `Traces: ${reqLabel}`));
    }
  }
}

// render_trace asked for the SPAN VIEW, not the dashboard: while focused,
// only the waterfall card renders. Tabs and Close exit focus.
let traceFocus = false;

function renderView(): void {
  hideTooltip();
  renderScopeHeader();
  mainEl.replaceChildren();
  if (authState.authRequired) {
    renderLoginPrompt(); // #17: survives resize-triggered re-renders
    return;
  }
  if (footerEl.style.display === "none") {
    footerEl.style.display = "";
    if (data && pulseWrapEl.hidden) renderPulse(data);
  }
  if (traceFocus && traceCard) {
    const back = el("button", "trace-close wf-back", "◂ Full dashboard");
    back.addEventListener("click", () => {
      traceFocus = false;
      renderView();
    });
    mainEl.appendChild(back);
    renderTraceCard(mainEl);
    return;
  }
  if (traceFocus) traceFocus = false; // the focused trace is gone — fall through
  if (!data && currentView !== "explore" && currentView !== "ask" && currentView !== "traces") {
    mainEl.appendChild(el("div", "empty", "Waiting for data…"));
    renderTraceCard(mainEl); // #4(r9): a pushed waterfall must not be hidden by a failed refresh
    return;
  }
  VIEWS.find((v) => v.id === currentView)!.render(data as DashboardData, mainEl);
  renderTraceCard(mainEl); // #22: survives re-renders
}

function setData(d: DashboardData): void {
  const unresolvedServerDefault = !embedded && rangeEl.value === SERVER_DEFAULT_VALUE && !rangeTouched && effectiveHours == null;
  const previousAgent = currentAgent();
  const dataAgent = d.meta.agent ?? "";
  const previousHours = currentHours();
  if (authState.authRequired) loginDraft = "";
  applyAuthoritativeDashboardData(authState); // #636: clear auth gate & any superseded pendingAgent
  data = d;
  panelsCached = false;
  inflightAgent = undefined; // the published meta.agent is authoritative now
  const hours = dashboardWindowHours(d);
  // Reflect the data's actual window in the range control, adding an option
  // when the server returns a window outside the built-in presets.
  if (hours != null) {
    selectRangeHours(hours);
    if (!embedded) serverWindowLearned = true;
    if (unresolvedServerDefault) restampServerDefaultTraces(previousAgent, hours, dataAgent);
  }
  const nextHours = currentHours();
  if (
    nextHours !== previousHours &&
    exploreWindowHours != null &&
    exploreWindowHours !== nextHours
  ) exploreSpecChanged();
  const bytes = d.meta.bytes_processed;
  const fmtBytes =
    bytes == null
      ? null
      : bytes >= 1e9
        ? `${(bytes / 1e9).toFixed(2)} GB`
        : bytes >= 1e6
          ? `${(bytes / 1e6).toFixed(1)} MB`
          : `${Math.round(bytes / 1e3)} KB`;
  const updatedMs = timestampMs(d.meta.end);
  footEl.textContent =
    `BigQuery Agent Analytics · ${fmtCompact(d.overview.total_events)} events in window` +
    (Number.isNaN(updatedMs)
      ? ""
      : ` · updated ${new Date(updatedMs).toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}`) +
    (fmtBytes ? ` · ${fmtBytes} scanned${d.meta.cache_hit ? " (cached)" : ""}` : "");
  renderPulse(d);
  // #12: the payload's own scope is authoritative — the selector must show
  // the agent this data was actually filtered by, not a stale prior choice
  setAgentSelectOptions(agentEl, d.agentsList, dataAgent);
  // one failed panel must not read as "no data" — say which panels failed
  const failed = Object.keys(d.meta.section_errors ?? {});
  if (failed.length) {
    statusEl.textContent = `${failed.length} panel${failed.length > 1 ? "s" : ""} failed to load: ${failed.join(", ")}`;
    statusEl.classList.add("error");
  } else {
    statusEl.textContent = "";
    statusEl.classList.remove("error");
  }
  syncHash();
  renderView();
}

function extractData(result: any): DashboardData | null {
  const sc = result?.structuredContent;
  if (sc?.data?.overview) return sc.data as DashboardData;
  for (const c of result?.content ?? []) {
    if (c.type === "text") {
      try {
        const parsed = JSON.parse(c.text);
        if (parsed?.data?.overview) return parsed.data;
        if (parsed?.overview) return parsed;
      } catch {
        /* not JSON — skip */
      }
    }
  }
  return null;
}

let appBridge: App | null = null;

// Standalone (no MCP host): served over HTTP the page fetches live data from
// its own server, and a failed fetch is a real error — never silently
// replaced with sample data. Only the from-disk (file://) preview uses mocks.
async function fetchStandalone(
  hours: number | null,
  agent: string | undefined,
  signal: AbortSignal,
): Promise<DashboardData> {
  if (location.protocol.startsWith("http")) {
    // hours === null → let the server apply its configured default window
    const q = new URLSearchParams();
    if (hours != null) q.set("time_range_hours", String(hours));
    if (agent) q.set("agent", agent);
    const res = await fetch(`api/dashboard?${q}`, { signal, headers: authHeaders() });
    let body: any = null;
    try {
      body = await res.json();
    } catch {
      throw new Error(`HTTP ${res.status}: response was not JSON`);
    }
    if (!res.ok) throw new HttpError(body?.error ?? `HTTP ${res.status}`, res.status, res.headers?.get?.("retry-after") ?? null);
    if (!body?.data?.overview) throw new Error("malformed dashboard payload");
    return body.data as DashboardData;
  }
  const h = hours ?? currentHours();
  const end = new Date();
  const start = new Date(end.getTime() - h * 3_600_000);
  return mockDashboard(start, end, h <= 72 ? "hour" : "day", agent ?? null);
}

// Token sign-in for protected servers: the token is exchanged for an HttpOnly
// cookie via POST /auth/login and never appears in a URL. The prompt is app
// STATE (#17) — a resize/re-render rebuilds it instead of erasing it.
let loginDraft = ""; // #15: a half-typed token survives resize re-renders
let loginInflight = false;
let loginPromptGen = 0;

function renderLoginPrompt(initialNote?: string): void {
  const gen = ++loginPromptGen;
  authState.authRequired = true;
  const liveThrottle = activeAuthThrottleNote(authState);
  if (initialNote !== undefined && initialNote !== "") {
    authState.authPromptNote =
      isAuthThrottleMessage(initialNote) && liveThrottle ? liveThrottle : initialNote;
  } else {
    authState.authPromptNote = resolveAuthPromptNote(authState);
  }
  hideTooltip();
  pulseWrapEl.hidden = true;
  footerEl.style.display = "none";
  renderScopeHeader();
  statusEl.textContent = "";
  statusEl.classList.remove("error");
  mainEl.classList.remove("loading");
  mainEl.replaceChildren();
  const { card, body } = chartCard("Sign in", "this dashboard requires an access token", []);
  const row = el("div", "ask-row");
  const input = el("input", "ask-input") as HTMLInputElement;
  input.type = "password";
  input.placeholder = "Access token";
  input.setAttribute("aria-label", "Access token");
  input.value = loginDraft;
  input.addEventListener("input", () => {
    loginDraft = input.value;
  });
  const btn = el("button", "run-btn", "Sign in");
  btn.disabled = loginInflight;
  const note = el("div", "sub", authState.authPromptNote);
  const submit = async (): Promise<void> => {
    if (loginInflight || btn.disabled) return;
    loginInflight = true;
    btn.disabled = true;
    try {
      const res = await loginWithToken(input.value).catch(() => ({
        ok: false as const,
        error: "Sign-in request failed — try again.",
        status: undefined,
        retryAfter: null,
        rawError: "",
      }));
      if (res.ok) {
        loginInflight = false;
        loginDraft = "";
        input.value = "";
        clearAuthThrottle(authState);
        if (!authState.authRequired) {
          // Even if an earlier 200 already closed Sign-in (and may have launched
          // a pre-cookie refresh), advance authEpoch so any stale pre-cookie 401
          // retries with the new session instead of reopening Sign-in.
          authState.authEpoch++;
          authState.authPromptNote = "";
          return;
        }
        applyStandaloneLoginSuccess(authState);
        resetStandaloneInflightAfterLogin();
        panelsCached = data != null;
        renderView();
        void refresh();
      } else {
        loginInflight = false;
        if (!authState.authRequired) return;
        if (res.status === 429 && isAuthThrottleMessage(res.rawError ?? "")) {
          recordAuthThrottle(authState, res.rawError ?? "", res.retryAfter ?? null);
        }
        authState.authPromptNote = res.error ?? "Invalid token — try again.";
        if (gen === loginPromptGen) {
          btn.disabled = false;
          note.textContent = authState.authPromptNote;
        } else {
          renderView();
        }
      }
    } finally {
      loginInflight = false;
    }
  };
  btn.addEventListener("click", () => void submit());
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") void submit();
  });
  row.appendChild(input);
  row.appendChild(btn);
  body.appendChild(row);
  body.appendChild(note);
  mainEl.appendChild(card);
  input.focus();
}

let rangeTouched = false;
let serverWindowLearned = false;

// Only the most recent refresh may publish results: a slow older request must
// never overwrite newer filters (monotonic sequence + abort for HTTP).
let refreshSeq = 0;
let panelsCached = false; // retain the cached label after a failed refresh or while reloading after sign-in
let inflightAbort: AbortController | null = null;
// #9: host tool calls cannot be cancelled, so embedded refreshes are
// single-flight — while one is in flight, newer scopes queue (latest only)
// and rerun after it settles instead of stacking 10-query loads.
let embeddedRefreshBusy = false;
let embeddedRefreshQueued = false;

async function refresh(staleRetried = false): Promise<void> {
  if (embedded && embeddedRefreshBusy) {
    embeddedRefreshQueued = true; // controls/pendingAgent stay untouched for the rerun
    refreshSeq++; // #5(r7): the in-flight refresh must not publish or reset controls
    return;
  }
  const seq = ++refreshSeq;
  const reqEpoch = authState.authEpoch;
  inflightAbort?.abort();
  const abort = new AbortController();
  inflightAbort = abort;

  const hours = currentHours(); // #18: honor a non-preset effective window
  // #6(r5): a pushed scope is authoritative — "" is the explicit all-agents
  // sentinel and must CLEAR a previously selected agent, not defer to it.
  // If a replacement refresh aborts an earlier in-flight refresh (e.g., signing
  // in while the initial #agent=... load is still pending), carry inflightAgent
  // forward so the filter is not silently dropped when agentEl is still empty.
  const isPendingOpt = [...agentEl.options].some((o) => o.value === agentEl.value && o.dataset?.pendingAgent);
  const pushed =
    authState.pendingAgent !== undefined
      ? authState.pendingAgent
      : inflightAgent !== undefined && (inflightAgent !== agentEl.value || isPendingOpt)
        ? inflightAgent
        : undefined;
  authState.pendingAgent = undefined;
  const agent = pushed !== undefined ? pushed || undefined : agentEl.value || undefined;
  inflightAgent = agent ?? ""; // #1(r24): the consumed scope stays visible to currentAgent()
  mainEl.classList.add("loading");
  statusEl.textContent = "Refreshing…";
  statusEl.classList.remove("error");
  try {
    let d: DashboardData | null;
    if (embedded && appBridge) {
      embeddedRefreshBusy = true;
      try {
        const result = await appBridge.callServerTool({
          name: "query_agent_metrics",
          arguments: { time_range_hours: hours, ...(agent ? { agent } : {}) },
        });
        const err = toolResultError(result);
        if (err) throw new Error(err);
        d = extractData(result);
      } finally {
        embeddedRefreshBusy = false;
        if (embeddedRefreshQueued) {
          embeddedRefreshQueued = false;
          setTimeout(() => void refresh(), 0); // rerun with the latest scope
        }
      }
      if (!d) throw new Error("no data in tool result");
    } else {
      d = await fetchStandalone(rangeTouched ? hours : null, agent, abort.signal);
    }
    if (seq !== refreshSeq) return; // superseded by a newer request
    setData(d);
  } catch (e) {
    if (seq !== refreshSeq || (e instanceof DOMException && e.name === "AbortError")) return;
    inflightAgent = undefined;
    panelsCached = true;
    const detail = e instanceof Error ? e.message : String(e);
    const hasCachedPanels = data != null && !authState.authRequired; // sign-in hides every view
    if (!embedded) {
      const status = e instanceof HttpError ? e.status : null;
      const retryAfter = e instanceof HttpError ? e.retryAfter : null;
      const outcome = applyStandaloneDashboardFailure(authState, status, detail, retryAfter, hasCachedPanels, pushed, reqEpoch);
      if (outcome.action === "stale") {
        if (!staleRetried) {
          void refresh(true);
        } else {
          statusEl.textContent = data
            ? "Session updated — change range or reload to refresh."
            : "Session updated — reload to retry.";
          statusEl.classList.remove("error");
        }
        renderScopeHeader();
        return;
      }
      if (outcome.action === "login") {
        renderLoginPrompt(outcome.note);
        return;
      }
      if (outcome.action === "banner") {
        statusEl.textContent = outcome.note;
        statusEl.classList.add("error");
        if (!hasKnownWindow() && currentView === "traces") {
          renderView();
        } else {
          renderScopeHeader();
        }
        return;
      }
      if (!hasKnownWindow() && currentView === "traces") {
        renderView();
      } else {
        renderScopeHeader();
      }
    } else {
      if (pushed !== undefined && authState.pendingAgent === undefined) authState.pendingAgent = pushed;
      if (hasCachedPanels) renderScopeHeader();
    }
    statusEl.textContent = hasCachedPanels
      ? `Refresh failed: ${detail} — cached dashboard panels show previously loaded data`
      : `Load failed: ${detail}`;
    statusEl.classList.add("error");
  } finally {
    if (seq === refreshSeq) {
      mainEl.classList.remove("loading");
      inflightAgent = undefined;
    }
  }
}

// ------------------------------------------------------------ trace drill-down

async function fetchTrace(traceId: string, signal?: AbortSignal): Promise<{ events: TraceEvent[]; truncated: boolean }> {
  const hours = currentQueryHours();
  if (embedded && appBridge) {
    const result: any = await appBridge.callServerTool({
      name: "get_trace",
      arguments: { trace_id: traceId, ...timeRangeArgument(hours) },
    });
    const err = toolResultError(result);
    if (err) throw new Error(err);
    const d = result?.structuredContent?.data;
    if (Array.isArray(d?.events)) return { events: d.events, truncated: !!d.truncated };
    if (Array.isArray(d)) return { events: d, truncated: false }; // older servers
    throw new Error("no trace data in tool result");
  }
  if (location.protocol.startsWith("http")) {
    const q = new URLSearchParams({ trace_id: traceId, ...(hours == null ? {} : { time_range_hours: String(hours) }) });
    const res = await fetch(`api/trace?${q}`, { headers: authHeaders(), signal });
    const body: any = await res.json().catch(() => null);
    if (!res.ok) throw new HttpError(body?.error ?? `HTTP ${res.status}`, res.status, res.headers?.get?.("retry-after") ?? null);
    return { events: body?.data ?? [], truncated: !!body?.truncated };
  }
  return { events: mockTrace(traceId, currentHours()), truncated: false }; // r15 residual: preview honors the active window
}

// #22: the open trace lives in state and is re-rendered after any full
// re-render (resize, refresh) instead of being silently destroyed.
interface TraceCardState {
  traceId: string;
  view: string; // the tab the trace was opened from
  events: TraceEvent[] | null; // null while loading
  truncated: boolean;
  error: string | null;
}
let traceCard: TraceCardState | null = null;
// #6: a trace fetched under an old window must not publish under a new one
let traceGen = 0;
let traceAbort: AbortController | null = null;

// Waterfall: spans as duration bars on a shared time axis, indented by
// parent-child depth — the classic tracing view (LLM=blue, tool=orange,
// other=aqua; errors outlined and labeled, never color-alone).
// Expansion state for the CURRENT trace: collapsed parents hide their whole
// subtree; expanded leaves show an inline detail row. Reset per trace.
let wfStateTraceId: string | null = null;
const wfCollapsed = new Set<string>();
const wfExpandedDetails = new Set<string>();
// #3(r13): Enter/Space toggles rebuild the DOM — the toggled row's key is
// remembered so the recreated row receives focus instead of BODY
let wfPendingFocusKey: string | null = null;

function resetWaterfallState(traceId: string): void {
  if (wfStateTraceId !== traceId) {
    wfStateTraceId = traceId;
    wfCollapsed.clear();
    wfExpandedDetails.clear();
  }
}

function renderWaterfall(container: HTMLElement, events: TraceEvent[]): void {
  const { spans, totalMs } = buildSpans(events);
  if (!spans.length) return;

  const legend = el("div", "legend");
  for (const item of [
    { name: "LLM", cssVar: "--s1" },
    { name: "Tool", cssVar: "--s2" },
    { name: "Other", cssVar: "--s3" },
  ]) {
    const it = el("span", "item");
    const key = el("span", "key-rect");
    key.style.background = `var(${item.cssVar})`;
    it.appendChild(key);
    it.appendChild(document.createTextNode(item.name));
    legend.appendChild(it);
  }
  const errKey = el("span", "item");
  errKey.appendChild(el("span", "wf-err-key"));
  errKey.appendChild(document.createTextNode("Error"));
  legend.appendChild(errKey);
  container.appendChild(legend);

  const wf = el("div", "waterfall");
  // time axis with ~4 clean ticks
  const axis = el("div", "wf-axis");
  axis.appendChild(el("span", "wf-axis-label", ""));
  const ticksWrap = el("div", "wf-ticks");
  // #8(r10): density must follow the TRACK the labels actually live in — the
  // panel is wider than the track by the row-label column, so panel-based
  // counts overlap at 320px. Build from the panel as a first guess, then
  // remeasure the mounted track and rebuild if the answer differs.
  const buildTicks = (width: number): void => {
    ticksWrap.replaceChildren();
    const divisions = width < 200 ? 1 : width < 340 ? 2 : width < 560 ? 3 : 4;
    for (let t = 0; t <= divisions; t++) {
      const tick = el("span", "wf-tick", fmtMs((totalMs / divisions) * t));
      tick.style.left = `${(t / divisions) * 100}%`;
      if (t === divisions) tick.classList.add("last"); // anchored inside the track
      ticksWrap.appendChild(tick);
    }
  };
  buildTicks(Math.max(0, (mainEl.clientWidth || 800) - 120));
  requestAnimationFrame(() => {
    if (ticksWrap.isConnected && ticksWrap.clientWidth > 0) buildTicks(ticksWrap.clientWidth);
  });
  axis.appendChild(ticksWrap);
  wf.appendChild(axis);

  const kindVar: Record<string, string> = { llm: "--s1", tool: "--s2", other: "--s3" };
  const hasChildren = new Set<string>();
  for (const sp of spans) if (sp.parentId) hasChildren.add(sp.parentId);
  // #5(r13): visited-set walk — ancestry is unbounded now that parentId
  // survives the display-depth cap, and a malformed link can never loop
  const hiddenByCollapse = (sp: (typeof spans)[number]): boolean => {
    const visited = new Set<string>();
    let p = sp.parentId;
    while (p && !visited.has(p)) {
      if (wfCollapsed.has(p)) return true;
      visited.add(p);
      p = spans.find((x) => x.id === p)?.parentId ?? null;
    }
    return false;
  };
  spans.forEach((span, spanIdx) => {
    if (hiddenByCollapse(span)) return;
    const key = span.id ?? `orphan:${spanIdx}`;
    const parent = span.id != null && hasChildren.has(span.id);
    const row = el("div", "wf-row");
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.dataset.wfKey = key; // #3(r13): stable identity for focus restoration
    // parents expose subtree state; leaves expose detail-row state
    row.setAttribute("aria-expanded", String(parent ? !wfCollapsed.has(span.id!) : wfExpandedDetails.has(key)));
    const chevron = parent ? (wfCollapsed.has(span.id!) ? "▸ " : "▾ ") : "";
    const label = el("span", "wf-label", `${chevron}${span.error ? "! " : ""}${span.name}`);
    label.style.paddingLeft = `${span.depth * 12}px`;
    if (span.error) label.classList.add("error");
    if (parent) label.classList.add("wf-parent");
    row.appendChild(label);
    const track = el("span", "wf-track");
    const left = Math.min(99, (span.startMs / totalMs) * 100);
    if (span.instant) {
      const dot = el("span", "wf-dot");
      dot.style.left = `${left}%`;
      dot.style.background = `var(${kindVar[span.kind]})`;
      track.appendChild(dot);
    } else {
      const bar = el("span", `wf-bar${span.error ? " error" : ""}`);
      bar.style.left = `${left}%`;
      bar.style.width = `${Math.max(0.8, ((span.endMs - span.startMs) / totalMs) * 100)}%`;
      bar.style.background = `var(${kindVar[span.kind]})`;
      track.appendChild(bar);
    }
    row.appendChild(track);
    row.appendChild(el("span", "wf-dur", span.instant ? "·" : fmtMs(span.endMs - span.startMs)));
    const present = (x: number, y: number): void =>
      showTooltip(span.name, [
        { name: "start", value: `+${(span.startMs / 1000).toFixed(2)}s` },
        { name: "duration", value: span.instant ? "instant" : fmtMs(span.endMs - span.startMs), cssVar: kindVar[span.kind] },
        ...(span.agent ? [{ name: "agent", value: span.agent }] : []),
        ...(span.error ? [{ name: "status", value: span.detail || "ERROR", cssVar: "--s8" }] : []),
        ...(!span.error && span.detail ? [{ name: "detail", value: span.detail }] : []),
      ], x, y);
    row.addEventListener("pointermove", (e) => present(e.clientX, e.clientY));
    row.addEventListener("pointerleave", hideTooltip);
    row.addEventListener("focus", () => {
      const r = row.getBoundingClientRect();
      present(r.left + r.width / 2, r.bottom);
    });
    row.addEventListener("blur", hideTooltip);
    // click to dive deeper: parents toggle their subtree, leaves toggle an
    // inline detail row (agent, timing, tool origin / error / response)
    const toggle = (): void => {
      hideTooltip();
      if (parent) {
        if (wfCollapsed.has(span.id!)) wfCollapsed.delete(span.id!);
        else wfCollapsed.add(span.id!);
      } else if (wfExpandedDetails.has(key)) {
        wfExpandedDetails.delete(key);
      } else {
        wfExpandedDetails.add(key);
      }
      wfPendingFocusKey = key; // #3(r13): the rerender must give focus back
      renderView();
    };
    row.addEventListener("click", toggle);
    row.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggle();
      }
    });
    wf.appendChild(row);
    if (!parent && wfExpandedDetails.has(key)) {
      const detail = el("div", "wf-detail");
      detail.style.paddingLeft = `${span.depth * 12 + 14}px`;
      const line = (name: string, value: string): void => {
        const d = el("div", "wf-detail-line");
        d.appendChild(el("span", "wf-detail-k", name));
        d.appendChild(el("span", undefined, value));
        detail.appendChild(d);
      };
      line("start", `+${(span.startMs / 1000).toFixed(2)}s`);
      line("duration", span.instant ? "instant" : fmtMs(span.endMs - span.startMs));
      if (span.agent) line("agent", span.agent);
      if (span.error) line("status", span.detail || "ERROR");
      else if (span.detail) line("detail", span.detail);
      wf.appendChild(detail);
    }
  });
  container.appendChild(wf);
  if (wfPendingFocusKey != null) {
    const focusKey = wfPendingFocusKey;
    wfPendingFocusKey = null;
    requestAnimationFrame(() => {
      const target = wf.querySelector<HTMLElement>(`[data-wf-key="${CSS.escape(focusKey)}"]`);
      target?.focus();
    });
  }
}

function renderTraceCard(main: HTMLElement): void {
  const t = traceCard;
  if (!t || (!traceFocus && t.view !== currentView)) return;
  resetWaterfallState(t.traceId);
  const { card, body } = chartCard(`Trace ${t.traceId}`, "ordered agent_events for this trace", []);
  card.id = "trace-card";
  const h2 = card.querySelector("h2")!;
  const head = el("div", "trace-head");
  h2.replaceWith(head);
  head.appendChild(h2);
  const close = el("button", "trace-close", "Close");
  close.addEventListener("click", () => {
    // #4(r11): Close is an intent — in-flight AND queued trace loads die with it
    traceGen++;
    traceAbort?.abort();
    traceIntentEpoch++;
    embeddedTraceQueued = null;
    traceCard = null;
    if (traceFocus) {
      traceFocus = false; // leaving the focused span view returns to the dashboard
      renderView();
      return;
    }
    card.remove();
  });
  head.appendChild(close);

  if (t.error) {
    body.appendChild(el("div", "empty error", `Trace load failed: ${t.error}`));
  } else if (!t.events) {
    body.appendChild(el("div", "empty", "Loading trace…"));
  } else if (!t.events.length) {
    body.appendChild(el("div", "empty", "No events found for this trace in the selected window"));
  } else {
    renderWaterfall(body, t.events);
    const log = statefulDetails("data-table", "Event log", `trace-log:${t.traceId}`);
    const t0 = Date.parse(t.events[0].timestamp);
    const list = el("div", "trace-timeline");
    for (const e of t.events) {
      const row = el("div", `trace-row${isErrorEvent(e) ? " error" : ""}`);
      row.appendChild(el("span", "trace-t", `+${((Date.parse(e.timestamp) - t0) / 1000).toFixed(1)}s`));
      row.appendChild(el("span", "trace-type", e.event_type));
      const detail =
        errorMessage(e.error_message) ??
        (e.tool_name
          ? `${e.tool_name}${e.tool_origin ? ` (${e.tool_origin})` : ""}`
          : (e.llm_response ?? e.agent ?? ""));
      const detailEl = el("span", "trace-detail", detail ?? "");
      if (detail) detailEl.title = detail;
      row.appendChild(detailEl);
      row.appendChild(el("span", "trace-lat", e.latency_ms != null ? fmtMs(e.latency_ms) : ""));
      list.appendChild(row);
    }
    log.appendChild(list);
    body.appendChild(log);
    if (t.truncated) {
      body.appendChild(
        el("div", "sub", `Showing the first ${t.events.length} events — the trace is longer; narrow the time window for the rest.`),
      );
    }
  }
  main.appendChild(card);
}

// #3(r9): host tool calls cannot be cancelled, so embedded trace loads are
// single-flight — rapid clicks queue only the LATEST trace id instead of
// stacking concurrent get_trace jobs against the shared admission cap.
let embeddedTraceBusy = false;
let embeddedTraceQueued: string | null = null;
// #2(r10): a host-pushed trace is the newest intent — it advances this epoch
// and clears the queue, and a captured dequeue must recheck before starting
let traceIntentEpoch = 0;

async function showTrace(traceId: string, staleRetried = false): Promise<void> {
  if (embedded && embeddedTraceBusy) {
    embeddedTraceQueued = traceId;
    return;
  }
  const gen = ++traceGen;
  const reqEpoch = authState.authEpoch;
  const targetView = staleRetried && traceCard?.traceId === traceId ? traceCard.view : currentView;
  traceAbort?.abort();
  const abort = new AbortController();
  traceAbort = abort;
  traceCard = { traceId, view: targetView, events: null, truncated: false, error: null };
  renderView();
  document.getElementById("trace-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  focusTraceCard(); // #3(r22): the clicked list button was just replaced
  if (embedded) embeddedTraceBusy = true;
  try {
    const { events, truncated } = await fetchTrace(traceId, abort.signal);
    if (gen !== traceGen || traceCard?.traceId !== traceId) return; // window changed or replaced
    traceCard = { ...traceCard, events, truncated };
  } catch (err) {
    if (gen !== traceGen || traceCard?.traceId !== traceId) return;
    if (err instanceof DOMException && err.name === "AbortError") return;
    const handled = handleStandaloneSecondaryAuthError(err, reqEpoch);
    if (handled.stale) {
      if (!staleRetried) {
        void showTrace(traceId, true);
        return;
      }
      traceCard = { ...traceCard, error: "Session updated — click the trace again to retry." };
    } else if (handled.loginOpened) {
      traceCard = null;
      return;
    } else {
      traceCard = { ...traceCard, error: handled.message };
    }
  } finally {
    if (embedded) {
      if (embeddedTraceQueued) {
        const next = embeddedTraceQueued;
        embeddedTraceQueued = null;
        const epoch = traceIntentEpoch; // #2(r10)
        setTimeout(() => {
          embeddedTraceBusy = false;
          if (epoch !== traceIntentEpoch) return; // a host trace arrived meanwhile
          const latest = embeddedTraceQueued ?? next;
          embeddedTraceQueued = null;
          void showTrace(latest);
        }, 0);
      } else {
        embeddedTraceBusy = false;
      }
    }
  }
  const restoreFocus = snapshotFocusForTrace(); // #4(r23): decide BEFORE replacing the DOM
  renderView();
  if (!authState.authRequired) restoreFocus();
}

// #4(r23): the loaded trace render must not STEAL focus — it may claim it
// only when the user still owned the old trace card (or already lost focus
// to BODY). A user who moved to another control mid-load keeps that control:
// we re-find its recreated equivalent by wf-key, id, or class+label.
function snapshotFocusForTrace(): () => void {
  const prev = document.activeElement as HTMLElement | null;
  if (!prev || prev === document.body || prev.closest("#trace-card")) {
    return () => focusTraceCard();
  }
  const wfKey = prev.dataset?.wfKey;
  const id = prev.id;
  const cls = (prev.className || "").split(" ")[0];
  const parentCls = ((prev.parentElement?.className as string) || "").split(" ")[0];
  const text = prev.textContent;
  return () => {
    if (document.activeElement !== document.body) return; // their control survived
    let target: HTMLElement | null = null;
    if (wfKey) target = document.querySelector<HTMLElement>(`[data-wf-key="${CSS.escape(wfKey)}"]`);
    else if (id) target = document.getElementById(id);
    else if (cls) {
      target = [...document.querySelectorAll<HTMLElement>(`.${CSS.escape(cls)}`)].find((e) => e.textContent === text) ?? null;
    } else if (parentCls) {
      target = document.querySelector<HTMLElement>(`.${CSS.escape(parentCls)} ${prev.tagName.toLowerCase()}`);
    }
    target?.focus(); // and if we cannot re-find it, we take NOTHING
  };
}

// #3(r22): rerenders replace the element that held keyboard focus — when
// focus fell back to BODY, move it into the trace card (the first waterfall
// row once loaded, else Close) so keyboard flows continue from the card.
function focusTraceCard(): void {
  if (document.activeElement !== document.body) return; // the user still has a target
  const card = document.getElementById("trace-card");
  if (!card) return;
  const target = card.querySelector<HTMLElement>(".wf-row") ?? card.querySelector<HTMLElement>(".trace-close");
  target?.focus();
}

function invalidateTrace(): void {
  traceGen++;
  traceAbort?.abort();
  traceIntentEpoch++; // #4(r11): queued trace dispatches lose their intent too
  embeddedTraceQueued = null;
  traceCard = null; // an open trace belongs to the previous window
  invalidateAskScope(); // #5(r5): pending Ask answers belong to the old scope too
}

// #16: rapid filter changes coalesce into one refresh instead of racing
// several 10-query loads against the job-slot cap. #5(r7): the generation is
// invalidated IMMEDIATELY — not at debounce expiry — so an in-flight refresh
// (embedded included) loses publication rights the moment the scope changes
// and can never reset the controls before the queued rerun reads them.
let refreshDebounce: ReturnType<typeof setTimeout> | undefined;
function scheduleRefresh({ preserveTransientAgent = false }: { preserveTransientAgent?: boolean } = {}): void {
  const isPendingOpt = [...agentEl.options].some((o) => o.value === agentEl.value && o.dataset?.pendingAgent);
  const transientAgent = preserveTransientAgent
    ? authState.pendingAgent ?? inflightAgent ?? (isPendingOpt && agentEl.value ? agentEl.value : undefined)
    : undefined;
  refreshSeq++; // stale publication is dead from this instant
  inflightAbort?.abort(); // standalone work stops before the debounce, too
  // #3(r8): a LOCAL choice outranks any queued host push. A range change is
  // different: it keeps the active agent while moving that scope to a new
  // window, including while the dashboard request that supplied it is in flight.
  authState.pendingAgent = transientAgent;
  inflightAgent = undefined; // #1(r24): and outranks the superseded refresh's scope
  exploreSpecChanged(); // #15(r9): Explore results computed under the old scope are stale
  tracesGen++; // the trace-explorer list belongs to the old scope too
  tracesAbort?.abort();
  tracesRequest = null;
  tracesState.rows = null;
  tracesState.loading = false;
  tracesState.error = null; // #1(r13): a stale error must not block the new scope
  tracesState.key = "";
  clearTimeout(refreshDebounce);
  refreshDebounce = setTimeout(() => void refresh(), 250);
}

rangeEl.addEventListener("change", () => {
  const serverDefaultSelected = rangeEl.value === SERVER_DEFAULT_VALUE;
  const selectedOption = [...rangeEl.options].find((o) => o.value === rangeEl.value);
  rangeTouched = !serverDefaultSelected;
  if (serverDefaultSelected) serverWindowLearned = false;
  effectiveHours = selectedOption?.dataset?.dynamic ? Number(rangeEl.value) : null;
  if (!serverDefaultSelected) clearServerDefaultOption();
  invalidateTrace();
  scheduleRefresh({ preserveTransientAgent: true });
  syncHash();
  if (!authState.authRequired) renderView();
});
agentEl.addEventListener("change", () => {
  invalidateTrace();
  scheduleRefresh();
  setAgentSelectOptions(agentEl, data?.agentsList ?? [], agentEl.value);
  syncHash();
  if (!authState.authRequired) renderView();
});

let resizeTimer: ReturnType<typeof setTimeout> | undefined;
function scheduleRerender(): void {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    renderView();
    if (data && !authState.authRequired) renderPulse(data);
    renderTabs(); // #20(r5): keep the active tab scrolled into view after resize
  }, 150);
}
window.addEventListener("resize", scheduleRerender);
// MCP hosts can resize the iframe's content box without firing window.resize
let lastMainW = mainEl.clientWidth;
new ResizeObserver(() => {
  const w = mainEl.clientWidth;
  if (Math.abs(w - lastMainW) < 8) return;
  lastMainW = w;
  scheduleRerender();
}).observe(mainEl);

// share-link state: restore the time range before the first fetch
if (HASH_STATE.range && HASH_STATE.range !== SERVER_DEFAULT_VALUE && isPresetRange(HASH_STATE.range)) {
  rangeEl.value = HASH_STATE.range;
  rangeTouched = true;
  clearServerDefaultOption();
} else if (!embedded && location.protocol.startsWith("http")) {
  // Until the user picks a preset or the server supplies BQAA_DEFAULT_HOURS,
  // show "Server default" instead of misreporting the 168h HTML preset.
  ensureServerDefaultOption();
}

renderTabs();
renderView();

if (embedded) {
  const app = new App({ name: "BQAA Dashboard", version: "0.1.0" });
  app.ontoolresult = (result: any) => {
    const payload = result?.structuredContent?.data;
    // render_widget pushes a widget result: open Explore prefilled + rendered,
    // then sync the dashboard to the same scope for every other tab (#17).
    if (payload?.spec && Array.isArray(payload.rows)) {
      exploreOpSeq++; // supersede any in-flight Explore op
      invalidateTrace(); // #7: an open trace belongs to the previous scope
      explore.spec = { v: 1, filters: {}, ...payload.spec };
      if (payload.dry_run) {
        // #9(r10): a cost estimate is NOT a data result — rendering it as one
        // would claim the scoped query returned no rows
        explore.estimate = payload.estimated_bytes ?? null;
        explore.result = null;
      } else {
        explore.result = payload as WidgetResult;
        explore.estimate = null;
      }
      // keep the pushed widget's window as the effective one
      if (payload.window?.start && payload.window?.end) {
        const h = Math.round((Date.parse(payload.window.end) - Date.parse(payload.window.start)) / 3_600_000);
        if (Number.isInteger(h) && h > 0) {
          selectRangeHours(h);
        }
      }
      exploreWindowHours = currentHours();
      // promote the pushed scope so curated tabs match the widget; an absent
      // agent filter means ALL agents and must clear any previous selection
      const widgetAgent = payload.spec.filters?.agent ?? "";
      authState.pendingAgent = widgetAgent;
      setAgentSelectOptions(agentEl, data?.agentsList ?? [], widgetAgent);
      currentView = "explore";
      renderTabs();
      renderView();
      void refresh(); // always re-sync the dashboard to the pushed scope
      return;
    }
    // render_trace pushes a trace: open the waterfall card on the current view
    if (payload?.trace_id && Array.isArray(payload.events)) {
      traceGen++; // supersede any in-flight local trace fetch
      traceAbort?.abort();
      // #2(r10): revoke any QUEUED local trace too — latest-host-wins
      traceIntentEpoch++;
      embeddedTraceQueued = null;
      // #1(r9): adopt the pushed trace's window so the surrounding dashboard
      // is labeled and refreshed with the SAME scope the trace was fetched in
      const h = Math.trunc(Number(payload.time_range_hours));
      if (Number.isInteger(h) && h > 0) {
        selectRangeHours(h);
      }
      traceCard = {
        traceId: payload.trace_id,
        view: currentView,
        events: payload.events as TraceEvent[],
        truncated: !!payload.truncated,
        error: null,
      };
      traceFocus = true; // render_trace asked for the span view, not the dashboard
      renderView();
      document.getElementById("trace-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      // #3(r10): the pushed window is a GLOBAL scope change — already-loaded
      // panels, pending Ask answers, and Explore results all belong to the
      // old window. Invalidate them and re-query; the pushed trace stays.
      invalidateAskScope();
      scheduleRefresh();
      return;
    }
    // a host push is the newest truth — invalidate in-flight refreshes and
    // any trace whose scope no longer matches (#7)
    const d = extractData(result);
    if (d) {
      refreshSeq++;
      inflightAbort?.abort();
      embeddedRefreshQueued = false; // #4(r11): the host result IS the rerun
      invalidateTrace();
      // The host push is newer than a queued share-link/widget scope. Clear
      // that transient intent before setData adopts meta.agent and exposes it
      // in the selector (including agents absent from agentsList).
      authState.pendingAgent = undefined;
      setData(d);
    }
  };
  appBridge = app;
  app
    .connect()
    .catch((e: unknown) => {
      statusEl.textContent = `Host connection failed: ${e instanceof Error ? e.message : String(e)}`;
      statusEl.classList.add("error");
    });
} else {
  // Standalone preview (opened directly in a browser): sample data.
  void refresh();
}
