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

// UI primitives — formatting, DOM/SVG helpers, tooltip, charts, tiles,
// tables, and cards. STATELESS with respect to the dashboard: no scope
// generations, no host bridge, no view state live here (decomposition step 1,
// #4-r19). The two bits of local state are the tooltip element and the
// open-disclosure keys, both purely presentational.

import { WIDGET_MEASURES } from "./queries.js";
import type { AskResult, DashboardData, TimeBucket, TraceListRow } from "./types.js";

// Disclosure keys default to a per-view namespace; the app tells us which
// view is active without this module knowing view state.
let viewKey: () => string = () => "";
export function setViewKeyProvider(fn: () => string): void {
  viewKey = fn;
}

// ---------------------------------------------------------------- formatting

export const fmtInt = (v: number | null | undefined): string =>
  v == null ? "—" : Math.round(v).toLocaleString("en-US");

export const fmtCompact = (v: number | null | undefined): string => {
  if (v == null) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return `${(v / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
  if (a >= 1e4) return `${(v / 1e3).toFixed(1)}K`;
  return Math.round(v).toLocaleString("en-US");
};

export const fmtMs = (v: number | null | undefined): string => {
  if (v == null) return "—";
  if (v < 1000) return `${Math.round(v)} ms`;
  if (v < 60_000) return `${(v / 1000).toFixed(1)} s`;
  return `${(v / 60_000).toFixed(1)} min`;
};

export const fmtPct = (v: number | null | undefined): string => (v == null ? "—" : `${v}%`);

export const fmtUSD = (v: number | null | undefined): string => {
  if (v == null) return "—";
  if (v >= 1000) return `$${(v / 1000).toFixed(1)}K`;
  if (v >= 1) return `$${v.toFixed(2)}`;
  return `$${v.toFixed(4)}`;
};

export function widgetValueFmt(measure: string): (v: number | null) => string {
  const unit = WIDGET_MEASURES[measure]?.unit;
  if (unit === "ms") return fmtMs;
  if (unit === "pct") return (v) => fmtPct(v);
  return (v) => fmtCompact(v);
}

export function toCSV(head: string[], rows: string[][]): string {
  const esc = (s: string): string => {
    // formula-leading cells would execute in spreadsheet apps — neutralize
    const guarded = /^[=+\-@\t\r]/.test(s) ? `'${s}` : s;
    return /[",\n]/.test(guarded) ? `"${guarded.replaceAll('"', '""')}"` : guarded;
  };
  return [head, ...rows].map((r) => r.map(esc).join(",")).join("\n");
}

export function csvButton(filename: string, get: () => { head: string[]; rows: string[][] }): HTMLElement {
  const b = el("button", "link-btn", "CSV");
  b.setAttribute("aria-label", `Download ${filename} as CSV`);
  b.addEventListener("click", () => {
    const { head, rows } = get();
    const url = URL.createObjectURL(new Blob([toCSV(head, rows)], { type: "text/csv" }));
    const a = el("a");
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  });
  return b;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// #636: Buckets are truncated in UTC on the server — label them in UTC so
// dates never shift for negative-offset viewers and half-hour offsets never
// display fabricated :00 local hours.
export function bucketLabel(iso: string, granularity: "hour" | "day"): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const md = `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
  if (granularity === "day") return `${md} UTC`;
  return `${md}, ${String(d.getUTCHours()).padStart(2, "0")}:00 UTC`;
}

// #636: Shared MCP tool-result error extraction so embedded views surface
// quota/admission errors instead of silently treating failures as empty data.
export function toolResultError(result: any): string | null {
  if (!result?.isError) return null;
  const text = (result.content ?? [])
    .filter((c: any) => c?.type === "text" && typeof c.text === "string" && c.text.trim())
    .map((c: any) => c.text.trim())
    .join(" ");
  return text || "Tool call failed";
}

export function validateTraceListRows(rows: unknown): TraceListRow[] {
  if (!Array.isArray(rows)) throw new Error("no trace list in tool result");
  for (const row of rows) {
    if (!row || typeof row !== "object") {
      throw new Error("malformed trace row in tool result");
    }
    const r = row as Record<string, unknown>;
    if (
      typeof r.trace_id !== "string" ||
      typeof r.start_ts !== "string" ||
      (r.duration_ms != null && (typeof r.duration_ms !== "number" || !Number.isFinite(r.duration_ms))) ||
      typeof r.events !== "number" ||
      !Number.isFinite(r.events) ||
      typeof r.error_events !== "number" ||
      !Number.isFinite(r.error_events) ||
      (r.agents != null && typeof r.agents !== "string")
    ) {
      throw new Error("malformed trace row in tool result");
    }
  }
  return rows as TraceListRow[];
}

export function extractTraceListRows(result: any): TraceListRow[] {
  const err = toolResultError(result);
  if (err) throw new Error(err);
  return validateTraceListRows(result?.structuredContent?.data);
}

export function isAuthThrottleMessage(message: string): boolean {
  return /too many failed (?:authentication|login) attempts/i.test(message);
}

export function parseRetryAfterSec(retryAfterHeader?: string | null): number | null {
  const parsed = retryAfterHeader != null ? Number(retryAfterHeader.trim()) : NaN;
  return Number.isFinite(parsed) && parsed > 0 ? Math.ceil(parsed) : null;
}

export function authFailureNote(status: number, bodyError?: string | null, retryAfterHeader?: string | null): string {
  if (status === 429) {
    const sec = parseRetryAfterSec(retryAfterHeader);
    const base = (bodyError ?? "").trim() || "Too many failed authentication attempts.";
    if (sec != null) {
      const stem = base.replace(/[\s.—-]*retry shortly[\s.—-]*$/i, "").replace(/[\s.—-]+$/, "");
      return `${stem || "Too many failed authentication attempts"} — retry in ${sec}s.`;
    }
    return /retry/i.test(base) ? base : `${base} Retry shortly.`;
  }
  return (bodyError ?? "").trim() || "Invalid token — try again.";
}

export interface StandaloneAuthOutcome {
  action: "login" | "banner" | "error" | "stale";
  note: string;
}

export interface StandaloneAuthState {
  authRequired: boolean;
  authPromptNote: string;
  pendingAgent: string | undefined;
  authEpoch: number;
  authThrottleUntilMs?: number;
  authThrottleBaseMsg?: string;
}

export function recordAuthThrottle(
  state: StandaloneAuthState,
  detail: string,
  retryAfter: string | null,
  now = Date.now(),
): void {
  const sec = parseRetryAfterSec(retryAfter);
  if (sec == null) {
    if ((state.authThrottleUntilMs ?? 0) <= now) clearAuthThrottle(state);
    return;
  }
  const until = now + sec * 1000;
  if (until > (state.authThrottleUntilMs ?? 0)) {
    state.authThrottleUntilMs = until;
    state.authThrottleBaseMsg = detail;
  }
}

export function clearAuthThrottle(state: StandaloneAuthState): void {
  state.authThrottleUntilMs = 0;
  state.authThrottleBaseMsg = "";
}

export function activeAuthThrottleNote(state: StandaloneAuthState, now = Date.now()): string {
  const until = state.authThrottleUntilMs ?? 0;
  if (until <= now) return "";
  const remSec = Math.max(1, Math.ceil((until - now) / 1000));
  return authFailureNote(429, state.authThrottleBaseMsg, String(remSec));
}

// Recomputes active throttle countdown guidance and clears expired throttle
// deadline state (plus any frozen throttle note) as a side effect.
export function resolveAuthPromptNote(state: StandaloneAuthState, now = Date.now()): string {
  const active = activeAuthThrottleNote(state, now);
  if (active) {
    if (!state.authPromptNote || isAuthThrottleMessage(state.authPromptNote)) {
      return active;
    }
    return state.authPromptNote;
  }
  if ((state.authThrottleUntilMs ?? 0) > 0) {
    if (state.authPromptNote && isAuthThrottleMessage(state.authPromptNote)) {
      state.authPromptNote = "";
    }
    clearAuthThrottle(state);
  }
  return state.authPromptNote;
}

export interface HashAgentResolution {
  changed: boolean;
  selectValue?: string;
  /** Validated destination hash agent to keep after scheduleRefresh() until <select> adopts it. */
  pendingAgent: string | undefined;
}

// #636: Compare hash navigation against the active scope (including any
// pending/in-flight #agent=...), AND preserve a validated unknown destination
// hash agent even when unchanged so changing another filter (e.g. range)
// before the first dashboard load finishes never drops `#agent=...`.
export function resolveHashAgentUpdate(
  hashAgent: string,
  activeAgent: string,
  knownOptions: readonly string[],
): HashAgentResolution {
  const validUnknown = hashAgent !== "" && !knownOptions.includes(hashAgent) && hashAgent.length <= 200;
  if (hashAgent === activeAgent) {
    return { changed: false, pendingAgent: validUnknown ? hashAgent : undefined };
  }
  if (hashAgent === "" || knownOptions.includes(hashAgent)) {
    return { changed: true, selectValue: hashAgent, pendingAgent: undefined };
  }
  if (validUnknown) {
    return { changed: true, pendingAgent: hashAgent };
  }
  return { changed: false, pendingAgent: undefined };
}

export function canOpenLoginPromptForEpoch(state: StandaloneAuthState, requestAuthEpoch: number): boolean {
  return requestAuthEpoch === state.authEpoch;
}

// #636: Shared standalone auth/throttle decision logic so a shared-IP 429 does
// not wipe an already-loaded dashboard, while initial/stale-cookie 429s prompt
// with Retry-After guidance and clear cleanly once a subsequent 200 succeeds.
export function classifyStandaloneAuthFailure(
  status: number | null,
  detail: string,
  retryAfter: string | null,
  hasLoadedData: boolean,
): StandaloneAuthOutcome {
  if (status === 429 && isAuthThrottleMessage(detail)) {
    const note = authFailureNote(429, detail, retryAfter);
    return hasLoadedData
      ? { action: "banner", note: `${note} Cached dashboard panels show previously loaded data.` }
      : { action: "login", note };
  }
  if (status === 401 || (status == null && /\b(?:unauthorized|401)\b/i.test(detail))) {
    return { action: "login", note: "" };
  }
  return { action: "error", note: detail };
}

// Advances authEpoch on explicit POST /auth/login success so any delayed
// pre-login 401/429 can never replace the signed-in session or paint a stale
// Retry-After banner, while preserving pendingAgent for the post-login refresh.
export function applyStandaloneLoginSuccess(state: StandaloneAuthState): void {
  state.authRequired = false;
  state.authPromptNote = "";
  clearAuthThrottle(state);
  state.authEpoch++;
}

// Clears the standalone login gate while preserving pendingAgent (used when a
// non-dashboard 200 clears an active gate).
export function applyStandaloneDashboardSuccess(state: StandaloneAuthState): void {
  if (state.authRequired) state.authEpoch++;
  state.authRequired = false;
  state.authPromptNote = "";
  clearAuthThrottle(state);
}

// Clears both the login gate and any superseded pendingAgent when an
// authoritative dashboard payload (host push or completed refresh) is published.
export function applyAuthoritativeDashboardData(state: StandaloneAuthState): void {
  if (state.authRequired) state.authEpoch++;
  state.authRequired = false;
  state.authPromptNote = "";
  clearAuthThrottle(state);
  state.pendingAgent = undefined;
}

export function applyStandaloneDashboardFailure(
  state: StandaloneAuthState,
  status: number | null,
  detail: string,
  retryAfter: string | null,
  hasLoadedData: boolean,
  pushedAgent: string | undefined,
  requestAuthEpoch: number = state.authEpoch,
  now = Date.now(),
): StandaloneAuthOutcome {
  const outcome = classifyStandaloneAuthFailure(status, detail, retryAfter, hasLoadedData);
  if (pushedAgent !== undefined && state.pendingAgent === undefined) {
    state.pendingAgent = pushedAgent;
  }
  if ((outcome.action === "login" || outcome.action === "banner") && !canOpenLoginPromptForEpoch(state, requestAuthEpoch)) {
    return { action: "stale", note: "" };
  }
  if (status === 429 && isAuthThrottleMessage(detail)) {
    recordAuthThrottle(state, detail, retryAfter, now);
  }
  if (outcome.action === "login") {
    // Recompute any active Retry-After countdown from the deadline and drop it
    // once expired so concurrent or later 401s never preserve stale guidance.
    const currentNote = resolveAuthPromptNote(state, now);
    const liveThrottle = activeAuthThrottleNote(state, now);
    const preserveNote = state.authRequired && outcome.note === "" && currentNote !== "";
    state.authRequired = true;
    const nextNote =
      isAuthThrottleMessage(outcome.note) && liveThrottle ? liveThrottle : outcome.note;
    state.authPromptNote = preserveNote ? currentNote : nextNote || liveThrottle;
  }
  return outcome;
}

// ---------------------------------------------------------------- DOM utils

export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  cls?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

// Keep agent selector construction in one place so a share-link agent can be
// shown before dashboard data arrives, then cleanly replaced by the server's
// authoritative option list. A selected value outside `agents` is temporary.
export function setAgentSelectOptions(select: HTMLSelectElement, agents: string[], selected: string): void {
  select.replaceChildren();
  const all = el("option", undefined, "All agents");
  all.value = "";
  select.appendChild(all);
  for (const agent of agents) {
    const option = el("option", undefined, agent);
    option.value = agent;
    select.appendChild(option);
  }
  if (selected && !agents.includes(selected)) {
    const pending = el("option", undefined, selected) as HTMLOptionElement;
    pending.value = selected;
    pending.dataset.pendingAgent = "1";
    select.appendChild(pending);
  }
  select.value = selected;
}

// Query arguments deliberately omit an unresolved standalone window so the
// HTTP endpoint, rather than the UI's display preset, applies its configured
// default.
export function timeRangeArgument(hours: number | null): { time_range_hours?: number } {
  return hours == null ? {} : { time_range_hours: hours };
}

export function resolveStandaloneTimeRange(rangeTouched: boolean, hasData: boolean, hours: number): number | null {
  return rangeTouched || hasData ? hours : null;
}

const NS = "http://www.w3.org/2000/svg";
export function svgEl<K extends keyof SVGElementTagNameMap>(
  tag: K,
  attrs: Record<string, string | number> = {},
): SVGElementTagNameMap[K] {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
  return n;
}

// ---------------------------------------------------------------- tooltip

let tooltipEl: HTMLDivElement | null = null;
function getTooltipEl(): HTMLDivElement | null {
  if (!tooltipEl && typeof document !== "undefined") {
    tooltipEl = document.getElementById("tooltip") as HTMLDivElement | null;
  }
  return tooltipEl;
}

export interface TooltipRow {
  name: string;
  value: string;
  cssVar?: string;
}

export function showTooltip(title: string, rows: TooltipRow[], clientX: number, clientY: number): void {
  const tip = getTooltipEl();
  if (!tip) return;
  tip.replaceChildren();
  tip.appendChild(el("div", "tt-title", title));
  for (const r of rows) {
    const row = el("div", "tt-row");
    const key = el("span", "tt-key");
    key.style.background = r.cssVar ? `var(${r.cssVar})` : "transparent";
    row.appendChild(key);
    row.appendChild(el("span", "tt-val", r.value));
    row.appendChild(el("span", "tt-name", r.name));
    tip.appendChild(row);
  }
  tip.hidden = false;
  const rect = tip.getBoundingClientRect();
  let x = clientX + 14;
  let y = clientY + 14;
  if (x + rect.width > window.innerWidth - 8) x = clientX - rect.width - 14;
  if (y + rect.height > window.innerHeight - 8) y = clientY - rect.height - 14;
  tip.style.left = `${Math.max(4, x)}px`;
  tip.style.top = `${Math.max(4, y)}px`;
}

export function hideTooltip(): void {
  const tip = getTooltipEl();
  if (tip) tip.hidden = true;
}

// ---------------------------------------------------------------- scales

export function niceMax(raw: number): number {
  if (raw <= 0) return 1;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) {
    if (raw <= m * mag) return m * mag;
  }
  return 10 * mag;
}

// ---------------------------------------------------------------- line chart

export interface LineSeries {
  name: string;
  cssVar: string;
  values: Array<number | null>;
}

export function lineChart(
  container: HTMLElement,
  buckets: TimeBucket[],
  series: LineSeries[],
  opts: {
    yFmt: (v: number | null) => string;
    granularity: "hour" | "day";
    height?: number;
    ariaLabel: string;
    areaFirst?: boolean; // ~10% wash under the first series
    sectionError?: string;
  },
): void {
  const H = opts.height ?? 236;
  const W = Math.max(280, container.clientWidth || 560);
  const n = buckets.length;
  if (n === 0) {
    emptyNote(container, opts.sectionError);
    return;
  }

  const maxVal = niceMax(Math.max(1, ...series.flatMap((s) => s.values.filter((v): v is number => v != null))));
  // left margin sized to the widest y-tick label so units like "16.7 min" fit
  const TICKS = 4;
  const tickLabels = Array.from({ length: TICKS }, (_, k) => opts.yFmt((maxVal / TICKS) * (k + 1)));
  const m = {
    top: 10,
    right: 46,
    bottom: 22,
    left: Math.max(40, 12 + Math.max(...tickLabels.map((t) => t.length)) * 6.6),
  };
  const pw = W - m.left - m.right;
  const ph = H - m.top - m.bottom;
  const svg = svgEl("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.ariaLabel });

  const x = (i: number) => m.left + (n === 1 ? pw / 2 : (i / (n - 1)) * pw);
  const y = (v: number) => m.top + ph - (v / maxVal) * ph;

  // gridlines + y ticks (clean numbers)
  for (let t = 1; t <= TICKS; t++) {
    const v = (maxVal / TICKS) * t;
    const gy = y(v);
    const line = svgEl("line", { x1: m.left, x2: m.left + pw, y1: gy, y2: gy });
    line.setAttribute("class", "gridline");
    svg.appendChild(line);
    const label = svgEl("text", { x: m.left - 6, y: gy + 3, "text-anchor": "end" });
    label.textContent = tickLabels[t - 1];
    svg.appendChild(label);
  }
  const base = svgEl("line", { x1: m.left, x2: m.left + pw, y1: m.top + ph, y2: m.top + ph });
  base.setAttribute("class", "baseline");
  svg.appendChild(base);

  // x ticks — width-aware density, at most 6, so UTC labels never collide
  const maxXTicks = Math.min(6, Math.max(2, Math.floor(pw / (opts.granularity === "hour" ? 96 : 68))));
  const step = Math.max(1, Math.ceil(n / maxXTicks));
  for (let i = 0; i < n; i += step) {
    const label = svgEl("text", { x: x(i), y: H - 6, "text-anchor": "middle" });
    label.textContent = bucketLabel(buckets[i].ts, opts.granularity);
    svg.appendChild(label);
  }

  // series paths, end dots, selective end labels
  const endLabelYs: number[] = [];
  series.forEach((s, si) => {
    let d = "";
    let pen = false;
    let firstIdx = -1;
    let lastIdx = -1;
    s.values.forEach((v, i) => {
      if (v == null) {
        pen = false;
        return;
      }
      if (firstIdx < 0) firstIdx = i;
      lastIdx = i;
      d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
    });
    if (d && si === 0 && opts.areaFirst && firstIdx >= 0 && lastIdx > firstIdx) {
      const wash = svgEl("path", {
        d: `${d}L${x(lastIdx).toFixed(1)},${(m.top + ph).toFixed(1)}L${x(firstIdx).toFixed(1)},${(m.top + ph).toFixed(1)}Z`,
      });
      wash.style.fill = "var(--wash)";
      svg.appendChild(wash);
    }
    if (d) {
      const path = svgEl("path", {
        d,
        fill: "none",
        "stroke-width": 2,
        "stroke-linejoin": "round",
        "stroke-linecap": "round",
      });
      path.style.stroke = `var(${s.cssVar})`;
      svg.appendChild(path);
    }
    let last = -1;
    for (let i = n - 1; i >= 0; i--) {
      if (s.values[i] != null) {
        last = i;
        break;
      }
    }
    if (last >= 0) {
      const vy = y(s.values[last] as number);
      const dot = svgEl("circle", { cx: x(last), cy: vy, r: 4, "stroke-width": 2 });
      dot.style.fill = `var(${s.cssVar})`;
      dot.style.stroke = "var(--surface-1)";
      svg.appendChild(dot);
      // end label only when it won't collide with an earlier series' label
      if (!endLabelYs.some((py) => Math.abs(py - vy) < 13)) {
        endLabelYs.push(vy);
        const label = svgEl("text", { x: x(last) + 8, y: vy + 3 });
        label.textContent = opts.yFmt(s.values[last]);
        label.style.fill = "var(--ink-2)";
        svg.appendChild(label);
      }
    }
  });

  // crosshair + hover/focus layer
  const cross = svgEl("line", { y1: m.top, y2: m.top + ph, x1: 0, x2: 0, visibility: "hidden" });
  cross.setAttribute("class", "crosshair");
  svg.appendChild(cross);

  const overlay = svgEl("rect", {
    x: m.left,
    y: m.top,
    width: pw,
    height: ph,
    fill: "transparent",
    tabindex: 0,
  });
  overlay.setAttribute("class", "hit-overlay");
  let focusIdx = n - 1;

  const present = (i: number, cx: number, cy: number) => {
    cross.setAttribute("x1", String(x(i)));
    cross.setAttribute("x2", String(x(i)));
    cross.setAttribute("visibility", "visible");
    showTooltip(
      bucketLabel(buckets[i].ts, opts.granularity),
      series.map((s) => ({ name: s.name, value: opts.yFmt(s.values[i]), cssVar: s.cssVar })),
      cx,
      cy,
    );
  };
  overlay.addEventListener("pointermove", (e) => {
    const rect = svg.getBoundingClientRect();
    // #21(r5): the SVG may render scaled (max-width guard) — map client
    // coordinates into viewBox space before picking a bucket
    const px = (e.clientX - rect.left) * (W / rect.width) - m.left;
    const i = Math.max(0, Math.min(n - 1, Math.round((px / pw) * (n - 1))));
    focusIdx = i;
    present(i, e.clientX, e.clientY);
  });
  overlay.addEventListener("pointerleave", () => {
    cross.setAttribute("visibility", "hidden");
    hideTooltip();
  });
  const presentFocus = () => {
    const rect = svg.getBoundingClientRect();
    const scale = rect.width / W;
    present(focusIdx, rect.left + x(focusIdx) * scale, rect.top + (m.top + ph / 2) * scale);
  };
  overlay.addEventListener("focus", presentFocus);
  overlay.addEventListener("blur", () => {
    cross.setAttribute("visibility", "hidden");
    hideTooltip();
  });
  overlay.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") focusIdx = Math.max(0, focusIdx - 1);
    else if (e.key === "ArrowRight") focusIdx = Math.min(n - 1, focusIdx + 1);
    else return;
    e.preventDefault();
    presentFocus();
  });
  svg.appendChild(overlay);
  container.appendChild(svg);
}

// ------------------------------------------------------------ stacked columns

export interface ColumnSegment {
  name: string;
  cssVar: string;
  values: number[];
}

export function roundedTopRect(x: number, y: number, w: number, h: number, r: number): string {
  r = Math.min(r, h, w / 2);
  return `M${x},${y + h} L${x},${y + r} Q${x},${y} ${x + r},${y} L${x + w - r},${y} Q${x + w},${y} ${x + w},${y + r} L${x + w},${y + h} Z`;
}

export function stackedColumns(
  container: HTMLElement,
  buckets: TimeBucket[],
  segments: ColumnSegment[],
  opts: {
    yFmt: (v: number | null) => string;
    granularity: "hour" | "day";
    height?: number;
    ariaLabel: string;
    sectionError?: string;
  },
): void {
  const H = opts.height ?? 210;
  const W = Math.max(280, container.clientWidth || 560);
  const n = buckets.length;
  if (n === 0) {
    emptyNote(container, opts.sectionError);
    return;
  }

  const totals = buckets.map((_, i) => segments.reduce((a, s) => a + (s.values[i] ?? 0), 0));
  const maxVal = niceMax(Math.max(1, ...totals));
  // left margin sized to the widest y-tick label
  const TICKS = 4;
  const tickLabels = Array.from({ length: TICKS }, (_, k) => opts.yFmt((maxVal / TICKS) * (k + 1)));
  const m = {
    top: 10,
    right: 10,
    bottom: 22,
    left: Math.max(40, 12 + Math.max(...tickLabels.map((t) => t.length)) * 6.6),
  };
  const pw = W - m.left - m.right;
  const ph = H - m.top - m.bottom;
  const svg = svgEl("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": opts.ariaLabel });

  const band = pw / n;
  const colW = Math.min(24, Math.max(3, band * 0.6));
  const yOf = (v: number) => m.top + ph - (v / maxVal) * ph;

  for (let t = 1; t <= TICKS; t++) {
    const v = (maxVal / TICKS) * t;
    const gy = yOf(v);
    const line = svgEl("line", { x1: m.left, x2: m.left + pw, y1: gy, y2: gy });
    line.setAttribute("class", "gridline");
    svg.appendChild(line);
    const label = svgEl("text", { x: m.left - 6, y: gy + 3, "text-anchor": "end" });
    label.textContent = tickLabels[t - 1];
    svg.appendChild(label);
  }
  const base = svgEl("line", { x1: m.left, x2: m.left + pw, y1: m.top + ph, y2: m.top + ph });
  base.setAttribute("class", "baseline");
  svg.appendChild(base);

  const maxXTicks = Math.min(6, Math.max(2, Math.floor(pw / (opts.granularity === "hour" ? 96 : 68))));
  const tickStep = Math.max(1, Math.ceil(n / maxXTicks));
  for (let i = 0; i < n; i += tickStep) {
    const label = svgEl("text", { x: m.left + band * i + band / 2, y: H - 6, "text-anchor": "middle" });
    label.textContent = bucketLabel(buckets[i].ts, opts.granularity);
    svg.appendChild(label);
  }

  const GAP = 2; // surface gap between stacked segments
  for (let i = 0; i < n; i++) {
    const g = svgEl("g");
    (g as SVGGElement).classList.add("col");
    const cx = m.left + band * i + (band - colW) / 2;
    let cursor = m.top + ph;
    const visible = segments.filter((s) => (s.values[i] ?? 0) > 0);
    visible.forEach((s, si) => {
      const v = s.values[i] ?? 0;
      let h = (v / maxVal) * ph;
      const isTop = si === visible.length - 1;
      const yTop = cursor - h;
      if (si > 0) h = Math.max(0.5, h - GAP);
      const shape = isTop
        ? svgEl("path", { d: roundedTopRect(cx, cursor - ((s.values[i] ?? 0) / maxVal) * ph + (si > 0 ? GAP : 0), colW, h, 4) })
        : svgEl("rect", { x: cx, y: yTop + (si > 0 ? GAP : 0), width: colW, height: h });
      shape.style.fill = `var(${s.cssVar})`;
      g.appendChild(shape);
      cursor = yTop;
    });
    const hit = svgEl("rect", {
      x: m.left + band * i,
      y: m.top,
      width: band,
      height: ph,
      fill: "transparent",
      tabindex: 0,
    });
    hit.setAttribute("class", "hit-col");
    const presentAt = (cxp: number, cyp: number) => {
      const rows: TooltipRow[] = segments.map((s) => ({
        name: s.name,
        value: opts.yFmt(s.values[i] ?? 0),
        cssVar: s.cssVar,
      }));
      rows.push({ name: "Total", value: opts.yFmt(totals[i]) });
      showTooltip(bucketLabel(buckets[i].ts, opts.granularity), rows, cxp, cyp);
    };
    hit.addEventListener("pointermove", (e) => presentAt(e.clientX, e.clientY));
    hit.addEventListener("pointerleave", hideTooltip);
    hit.addEventListener("focus", () => {
      const r = svg.getBoundingClientRect();
      presentAt(r.left + cx, r.top + m.top + ph / 2);
    });
    hit.addEventListener("blur", hideTooltip);
    g.addEventListener("pointerenter", () => ((g as SVGGElement).style.filter = "brightness(1.08)"));
    g.addEventListener("pointerleave", () => ((g as SVGGElement).style.filter = ""));
    g.appendChild(hit);
    svg.appendChild(g);
  }
  container.appendChild(svg);
}

// ---------------------------------------------------------------- h-bars

export interface HBarSeg {
  cssVar: string;
  value: number;
}

export interface HBarRow {
  label: string;
  segs: HBarSeg[];
  display: string;
  tooltipTitle: string;
  tooltipRows: TooltipRow[];
}

export function hBars(container: HTMLElement, rows: HBarRow[], sectionError?: string): void {
  if (rows.length === 0) {
    emptyNote(container, sectionError);
    return;
  }
  const max = Math.max(1, ...rows.map((r) => r.segs.reduce((a, s) => a + s.value, 0)));
  const wrap = el("div", "hbar-rows");
  for (const r of rows) {
    const row = el("div", "hbar-row");
    row.tabIndex = 0;
    row.appendChild(el("div", "hbar-label", r.label));
    const track = el("div", "hbar-track");
    const visible = r.segs.filter((s) => s.value > 0);
    visible.forEach((s, i) => {
      const seg = el("div", `hbar-seg ${i === visible.length - 1 ? "end" : "start"}`);
      seg.style.width = `${(s.value / max) * 100}%`;
      seg.style.background = `var(${s.cssVar})`;
      track.appendChild(seg);
    });
    row.appendChild(track);
    row.appendChild(el("div", "hbar-value", r.display));
    row.addEventListener("pointermove", (e) => showTooltip(r.tooltipTitle, r.tooltipRows, e.clientX, e.clientY));
    row.addEventListener("pointerleave", hideTooltip);
    row.addEventListener("focus", () => {
      const rect = row.getBoundingClientRect();
      showTooltip(r.tooltipTitle, r.tooltipRows, rect.left + rect.width / 2, rect.bottom);
    });
    row.addEventListener("blur", hideTooltip);
    wrap.appendChild(row);
  }
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- table/tile

export interface Col<T> {
  label: string;
  get: (r: T) => string;
  cell?: (r: T) => HTMLElement; // custom cell content (e.g. drill-down button)
}

export function emptyNote(container: HTMLElement, sectionError?: string): void {
  container.appendChild(
    sectionError
      ? el("div", "empty error", `Query failed: ${sectionError}`)
      : el("div", "empty", "No data in this window"),
  );
}

export function table<T>(container: HTMLElement, cols: Col<T>[], rows: T[], sectionError?: string): void {
  if (rows.length === 0) {
    emptyNote(container, sectionError);
    return;
  }
  const scroll = el("div", "table-scroll");
  const t = el("table");
  const thead = el("thead");
  const hr = el("tr");
  for (const c of cols) hr.appendChild(el("th", undefined, c.label));
  thead.appendChild(hr);
  t.appendChild(thead);
  const tbody = el("tbody");
  for (const r of rows) {
    const tr = el("tr");
    for (const c of cols) {
      const td = el("td");
      if (c.cell) td.appendChild(c.cell(r));
      else td.textContent = c.get(r);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  t.appendChild(tbody);
  scroll.appendChild(t);
  container.appendChild(scroll);
}

// 12-point stat-tile sparkline: de-emphasis stroke, current period as accent dot
export function sparkline(values: Array<number | null>): SVGSVGElement | null {
  const nums = values.map((v) => v ?? 0);
  if (nums.length < 2) return null;
  const pts: number[] = [];
  const N = Math.min(12, nums.length);
  for (let i = 0; i < N; i++) {
    const lo = Math.floor((i / N) * nums.length);
    const hi = Math.max(lo + 1, Math.floor(((i + 1) / N) * nums.length));
    pts.push(nums.slice(lo, hi).reduce((a, b) => a + b, 0) / (hi - lo));
  }
  const W = 76;
  const H = 26;
  const max = Math.max(1, ...pts);
  const x = (i: number) => 2 + (i / (N - 1)) * (W - 8);
  const y = (v: number) => H - 3 - (v / max) * (H - 7);
  const svg = svgEl("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, "aria-hidden": "true" });
  svg.classList.add("spark");
  const path = svgEl("path", {
    d: pts.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(""),
    fill: "none",
    "stroke-width": 1.5,
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
  });
  path.style.stroke = "var(--spark-line)";
  svg.appendChild(path);
  const dot = svgEl("circle", { cx: x(N - 1), cy: y(pts[N - 1]), r: 2.5 });
  dot.style.fill = "var(--accent)";
  svg.appendChild(dot);
  return svg;
}

// Period-over-period delta chip: signed % change vs the preceding window.
// direction semantics: "bad" = an increase is a regression (errors, latency),
// "neutral" = informational only (volume metrics).
export interface TileDelta {
  cur: number | null | undefined;
  prev: number | null | undefined;
  upIs: "bad" | "neutral";
}

export function deltaChip(d: TileDelta): HTMLElement | null {
  if (d.cur == null || d.prev == null || d.prev === 0) return null;
  const pct = ((d.cur - d.prev) / Math.abs(d.prev)) * 100;
  if (!Number.isFinite(pct)) return null;
  const up = pct >= 0;
  const cls = d.upIs === "neutral" ? "neutral" : up ? "bad" : "good";
  const chip = el("span", `chip ${cls}`, `${up ? "▲" : "▼"} ${Math.abs(pct) < 10 ? Math.abs(pct).toFixed(1) : Math.round(Math.abs(pct))}%`);
  chip.title = "vs previous period";
  return chip;
}

export function tile(
  label: string,
  value: string,
  detail?: string,
  spark?: Array<number | null>,
  delta?: TileDelta,
): HTMLElement {
  const card = el("div", "card tile");
  card.appendChild(el("div", "label", label));
  const valueRow = el("div", "value-row");
  valueRow.appendChild(el("div", "value", value));
  if (delta) {
    const chip = deltaChip(delta);
    if (chip) valueRow.appendChild(chip);
  }
  card.appendChild(valueRow);
  if (detail) card.appendChild(el("div", "detail", detail));
  if (spark) {
    const s = sparkline(spark);
    if (s) card.appendChild(s);
  }
  return card;
}

// #2: a failed section must never render as an authoritative zero — KPIs
// derived from it show an explicit unavailable state instead.
export function unavailableTile(label: string): HTMLElement {
  return tile(label, "—", "unavailable — query failed");
}

export function sectionsFailed(d: DashboardData, ...names: string[]): string | null {
  for (const n of names) {
    const e = d.meta.section_errors?.[n];
    if (e) return e;
  }
  return null;
}

export function tileRow(...tiles: HTMLElement[]): HTMLElement {
  const row = el("div", "tile-row");
  tiles.forEach((t) => row.appendChild(t));
  return row;
}

export interface LegendItem {
  name: string;
  cssVar: string;
  kind: "line" | "rect";
}

// Every chart card can expose its exact numbers as an accessible table.
export interface ChartData {
  head: string[];
  rows: string[][];
}

// #22: open/closed disclosure state survives re-renders (resize, refresh)
const openDisclosures = new Set<string>();

export function statefulDetails(cls: string, summaryText: string, key: string): HTMLElement {
  const details = el("details", cls);
  details.appendChild(el("summary", undefined, summaryText));
  if (openDisclosures.has(key)) (details as HTMLDetailsElement).open = true;
  details.addEventListener("toggle", () => {
    if ((details as HTMLDetailsElement).open) openDisclosures.add(key);
    else openDisclosures.delete(key);
  });
  return details;
}

export function delegationSubtitle(returnedCount: number, totalPairs: number, chartLimit = 12): string {
  const base = "parent → child span relationships";
  const effectiveTotal = Math.max(totalPairs, returnedCount);
  const chartTruncated = returnedCount > chartLimit;
  const tableTruncated = effectiveTotal > returnedCount;
  if (chartTruncated && tableTruncated) {
    return `${base} (chart shows top ${chartLimit}; table & CSV show top ${returnedCount} of ${fmtInt(effectiveTotal)} pairs)`;
  }
  if (chartTruncated) {
    return `${base} (chart shows top ${chartLimit} of ${fmtInt(effectiveTotal)} pairs; table & CSV include all ${fmtInt(returnedCount)})`;
  }
  if (tableTruncated) {
    return `${base} (showing top ${returnedCount} of ${fmtInt(effectiveTotal)} pairs)`;
  }
  return base;
}

export function dataTable(dt: ChartData, stateKey?: string, summaryText = "Show data"): HTMLElement {
  const details = statefulDetails("data-table", summaryText, stateKey ?? `${viewKey()}:${dt.head.join("|")}`);
  const scroll = el("div", "table-scroll");
  const t = el("table");
  const thead = el("thead");
  const hr = el("tr");
  dt.head.forEach((h) => hr.appendChild(el("th", undefined, h)));
  thead.appendChild(hr);
  t.appendChild(thead);
  const tbody = el("tbody");
  dt.rows.forEach((r) => {
    const tr = el("tr");
    r.forEach((cell) => tr.appendChild(el("td", undefined, cell)));
    tbody.appendChild(tr);
  });
  t.appendChild(tbody);
  scroll.appendChild(t);
  details.appendChild(scroll);
  return details;
}

export function chartCard(
  title: string,
  sub: string | null,
  legend: LegendItem[],
  span: "full" | "half" = "full",
  csv?: { filename: string; get: () => { head: string[]; rows: string[][] } },
): { card: HTMLElement; body: HTMLElement } {
  const card = el("div", `card${span === "full" ? " span-full" : ""}`);
  if (csv) {
    const head = el("div", "card-head");
    head.appendChild(el("h2", undefined, title));
    head.appendChild(csvButton(csv.filename, csv.get));
    card.appendChild(head);
  } else {
    card.appendChild(el("h2", undefined, title));
  }
  if (sub) card.appendChild(el("div", "sub", sub));
  if (legend.length >= 2) {
    const lg = el("div", "legend");
    for (const item of legend) {
      const it = el("span", "item");
      const key = el("span", item.kind === "line" ? "key-line" : "key-rect");
      key.style.background = `var(${item.cssVar})`;
      it.appendChild(key);
      it.appendChild(document.createTextNode(item.name));
      lg.appendChild(it);
    }
    card.appendChild(lg);
  }
  const body = el("div");
  card.appendChild(body);
  return { card, body };
}

// ---------------------------------------------------------------- ask card

// Minimal, injection-safe renderer for the API's markdown-ish answers:
// headings, bullets, **bold**, `code` — everything else is plain text.
export function renderAnswer(text: string): HTMLElement {
  const wrap = el("div", "ans");
  for (const rawLine of text.split("\n")) {
    let line = rawLine.trimEnd();
    if (!line.trim()) continue;
    let cls = "ans-p";
    if (/^#{2,4} /.test(line)) {
      cls = "ans-h";
      line = line.replace(/^#{2,4} /, "");
    } else if (/^\s*[-*] /.test(line)) {
      cls = "ans-li";
      line = line.replace(/^\s*[-*] /, "");
    }
    const p = el("div", cls);
    for (const tok of line.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)) {
      if (tok.startsWith("**") && tok.endsWith("**")) p.appendChild(el("strong", undefined, tok.slice(2, -2)));
      else if (tok.startsWith("`") && tok.endsWith("`")) p.appendChild(el("code", undefined, tok.slice(1, -1)));
      else if (tok) p.appendChild(document.createTextNode(tok));
    }
    wrap.appendChild(p);
  }
  return wrap;
}

export function fmtCell(v: unknown): string {
  if (v == null) return "—";
  if (typeof v === "number") {
    if (Number.isInteger(v)) return v.toLocaleString("en-US");
    return Math.abs(v) < 1 ? v.toFixed(4) : v.toLocaleString("en-US", { maximumFractionDigits: 2 });
  }
  return String(v);
}

export function renderAskExchangeCard(ex: AskResult, onFollowup: (question: string) => void): HTMLElement {
  const card = el("div", "card span-full ask-exchange");
  card.appendChild(el("div", "ask-q", ex.question));
  if (ex.steps.length) card.appendChild(el("div", "sub", `${ex.steps.length} analysis steps · ${ex.steps.slice(0, 3).join(" · ")}`));
  if (ex.scope && ex.scope.verified === false) {
    card.appendChild(el("div", "empty error", "Scope not verified — the generated SQL may cover a different slice than the label."));
  }
  card.appendChild(renderAnswer(ex.answer));
  if (ex.sql) {
    const det = statefulDetails("data-table", "Generated SQL", `ask-sql:${ex.question}`);
    const pre = el("pre", "ask-sql");
    pre.textContent = ex.sql;
    det.appendChild(pre);
    card.appendChild(det);
  }
  if (ex.rows.length) {
    const cols = ex.schema.length ? ex.schema : Object.keys(ex.rows[0]);
    card.appendChild(
      dataTable(
        {
          head: cols,
          rows: ex.rows.slice(0, 30).map((r) => cols.map((c) => fmtCell((r as Record<string, unknown>)[c]))),
        },
        `ask-data:${ex.question}`, // #22(r5): per-exchange, not per-column-shape
      ),
    );
  }
  if (ex.followups.length) {
    const chips = el("div", "ask-hints");
    for (const f of ex.followups) {
      const chip = el("button", "chip-btn", f);
      chip.addEventListener("click", () => onFollowup(f));
      chips.appendChild(chip);
    }
    card.appendChild(chips);
  }
  return card;
}
