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

import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { mockDashboard } from "../src/mock.js";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
let bundle;

async function appBundle() {
  if (!bundle) {
    const result = await build({
      absWorkingDir: root,
      entryPoints: ["src/mcp-app.ts"],
      bundle: true,
      format: "esm",
      platform: "browser",
      write: false,
      loader: { ".css": "empty" },
      alias: { "@modelcontextprotocol/ext-apps": path.join(root, "tests/ext-apps-stub.ts") },
    });
    bundle = result.outputFiles[0].text;
  }
  return bundle;
}

class ClassList {
  #names = new Set();
  add(...names) { names.filter(Boolean).forEach((name) => this.#names.add(name)); }
  remove(...names) { names.forEach((name) => this.#names.delete(name)); }
  contains(name) { return this.#names.has(name); }
  toString() { return [...this.#names].join(" "); }
}

function matches(node, selector) {
  if (selector.startsWith(".")) return node.classList.contains(selector.slice(1));
  if (selector.startsWith("#")) return node.id === selector.slice(1);
  const attr = selector.match(/^([a-z0-9-]+)?\[([^=]+)="([^"]+)"\]$/i);
  if (attr) return (!attr[1] || node.tagName === attr[1].toUpperCase()) && node.getAttribute(attr[2]) === attr[3];
  return node.tagName === selector.toUpperCase();
}

class NodeElement {
  constructor(tag, text = "") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentElement = null;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new ClassList();
    this.style = {};
    this.dataset = {};
    this.hidden = false;
    this.clientWidth = 800;
    this._text = text;
    this._value = "";
  }
  get id() { return this.getAttribute("id") ?? ""; }
  set id(value) { this.setAttribute("id", value); }
  get className() { return this.classList.toString(); }
  set className(value) {
    this.classList = new ClassList();
    String(value ?? "").split(/\s+/).filter(Boolean).forEach((name) => this.classList.add(name));
  }
  get textContent() { return this.children.length ? this.children.map((child) => child.textContent).join("") : this._text; }
  set textContent(value) { this.replaceChildren(); this._text = String(value ?? ""); }
  get options() { return this.children; }
  get value() { return this._value; }
  set value(value) { this._value = String(value ?? ""); }
  appendChild(child) { child.parentElement = this; this.children.push(child); return child; }
  replaceChildren(...children) {
    this.children.forEach((child) => { child.parentElement = null; });
    this.children = [];
    this._text = "";
    children.forEach((child) => this.appendChild(child));
  }
  remove() {
    if (!this.parentElement) return;
    const parent = this.parentElement;
    parent.children = parent.children.filter((child) => child !== this);
    if (parent.tagName === "SELECT" && parent.value === this.value) {
      parent.value = parent.children[0]?.value ?? "";
    }
    this.parentElement = null;
  }
  replaceWith(replacement) {
    if (!this.parentElement) return;
    const parent = this.parentElement;
    const index = parent.children.indexOf(this);
    parent.children[index] = replacement;
    replacement.parentElement = parent;
    this.parentElement = null;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name === "class") this.className = value;
    if (name.startsWith("data-")) this.dataset[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(value);
  }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }
  dispatchEvent(event) {
    event.target = this;
    for (const listener of this.listeners.get(event.type) ?? []) listener.call(this, event);
    return true;
  }
  click() { this.dispatchEvent({ type: "click" }); }
  focus() { globalThis.document.activeElement = this; }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) if (matches(node, selector)) return node;
    return null;
  }
  querySelectorAll(selector) {
    const found = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (matches(child, selector)) found.push(child);
        visit(child);
      }
    };
    visit(this);
    return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 800, bottom: 240, width: 800, height: 240 }; }
  scrollIntoView() {}
}

function makeEnvironment({ hash, embedded = false, fetchImpl, protocol = "https:" }) {
  const body = new NodeElement("body");
  const required = new Map();
  for (const id of ["view", "tabs", "scope-note", "status-note", "f-range", "f-agent", "pulse-wrap", "pulse", "foot-note", "tooltip"]) {
    const node = new NodeElement(id === "f-range" || id === "f-agent" ? "select" : "div");
    node.id = id;
    body.appendChild(node);
    required.set(id, node);
  }
  const serverDefault = new NodeElement("option", "Server default");
  serverDefault.id = "server-default";
  serverDefault.value = "server-default";
  required.get("f-range").appendChild(serverDefault);
  for (const [value, label] of [
    ["24", "Last 24 hours"],
    ["72", "Last 3 days"],
    ["168", "Last 7 days"],
    ["720", "Last 30 days"],
    ["2160", "Last 90 days"],
  ]) {
    const option = new NodeElement("option", label);
    option.value = value;
    required.get("f-range").appendChild(option);
  }
  required.get("f-range").value = embedded ? "168" : "server-default";
  const all = new NodeElement("option", "All agents");
  all.value = "";
  required.get("f-agent").appendChild(all);

  const document = {
    body,
    activeElement: body,
    createElement: (tag) => new NodeElement(tag),
    createElementNS: (_namespace, tag) => new NodeElement(tag),
    createTextNode: (text) => new NodeElement("#text", String(text)),
    getElementById: (id) => body.querySelector(`#${id}`),
    querySelector: (selector) => body.querySelector(selector),
    querySelectorAll: (selector) => body.querySelectorAll(selector),
  };
  const listeners = new Map();
  const location = { hash, protocol };
  const window = {
    innerWidth: 1024,
    innerHeight: 768,
    addEventListener(type, listener) {
      const current = listeners.get(type) ?? [];
      current.push(listener);
      listeners.set(type, current);
    },
    dispatchEvent(event) {
      for (const listener of listeners.get(event.type) ?? []) listener.call(this, event);
      return true;
    },
  };
  window.parent = embedded ? {} : window;
  const history = {
    replaceState(_state, _unused, nextHash) { location.hash = String(nextHash); },
  };

  Object.assign(globalThis, {
    document,
    window,
    location,
    history,
    fetch: fetchImpl,
    ResizeObserver: class { observe() {} },
    CSS: { escape: (value) => String(value) },
  });
  const clipboardWrites = [];
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { clipboard: { async writeText(value) { clipboardWrites.push(String(value)); } } },
  });
  return { clipboardWrites, document, location, required, window };
}

function response(status, body) {
  return { ok: status >= 200 && status < 300, status, headers: new Headers(), async json() { return body; } };
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function findButton(root, label) {
  return root.querySelectorAll("button").find((button) => button.textContent === label);
}

const GLOBAL_KEYS = [
  "document",
  "window",
  "location",
  "history",
  "fetch",
  "ResizeObserver",
  "CSS",
  "navigator",
  "__mountedApp",
  "__callServerTool",
];

function saveGlobals() {
  return GLOBAL_KEYS.map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]);
}

function restoreGlobals(saved) {
  for (const [key, descriptor] of saved) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else delete globalThis[key];
  }
}

async function mount(options) {
  const saved = saveGlobals();
  delete globalThis.__mountedApp;
  delete globalThis.__callServerTool;
  const environment = makeEnvironment(options);
  const source = await appBundle();
  await import(`data:text/javascript;base64,${Buffer.from(`${source}\n// mount ${Math.random()}`).toString("base64")}`);
  await new Promise((resolve) => setTimeout(resolve, 0));
  return { ...environment, restore: () => restoreGlobals(saved) };
}

test("mounted Explore remains usable after dashboard 503 and a range change", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-12-21T00:00:00Z", end: "2026-12-22T00:00:00Z" },
        },
      });
    },
  });
  t.after(env.restore);

  const initialRun = findButton(env.required.get("view"), "Run query");
  assert.ok(initialRun, "Explore controls render during the initial 503");
  assert.equal(env.required.get("status-note").classList.contains("error"), true);
  assert.match(
    env.required.get("status-note").textContent,
    /temporarily unavailable/,
    "503 error banner must surface the server error message rather than a header TypeError",
  );
  initialRun.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(
    requests.some((url) => url.startsWith("api/widget?") && !url.includes("time_range_hours=")),
    "Explore omits unresolved time_range_hours before any range change",
  );

  const range = env.required.get("f-range");
  range.value = "24";
  range.dispatchEvent({ type: "change" });
  assert.equal(env.location.hash, "#view=explore&range=24");
  const run = findButton(env.required.get("view"), "Run query");
  assert.ok(run, "range changes must not replace Explore with Waiting for data");
  run.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(requests.some((url) => url.startsWith("api/widget?") && url.includes("time_range_hours=24")));
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("mounted explicit hash range removes Server default during an initial 503", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore&range=72",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-12-19T00:00:00Z", end: "2026-12-22T00:00:00Z" },
        },
      });
    },
  });
  t.after(env.restore);

  const range = env.required.get("f-range");
  assert.equal(range.value, "72");
  assert.equal(range.options.some((option) => option.value === "server-default"), false);
  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(requests.some((url) => url.startsWith("api/widget?") && url.includes("time_range_hours=72")));
});

test("mounted file preview resolves Server default to a valid seven-day mock window", async (t) => {
  const env = await mount({
    hash: "#view=explore",
    protocol: "file:",
    fetchImpl: async () => { throw new Error("file preview must not fetch"); },
  });
  t.after(env.restore);

  assert.equal(env.required.get("status-note").classList.contains("error"), false);
  assert.equal(env.required.get("f-range").value, "168");
  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.match(env.required.get("view").textContent, /Window: last 7 days/);
});

test("mounted unresolved range is explicit and only a user-selected 168-hour range is sent", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          estimated_bytes: 12_345_678,
        },
      });
    },
  });
  t.after(env.restore);

  const range = env.required.get("f-range");
  assert.equal(range.options.find((option) => option.value === range.value)?.textContent, "Server default");
  range.dispatchEvent({ type: "change" });
  assert.equal(range.value, "server-default", "selecting Server default must not fall through to 24 hours");

  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  findButton(env.required.get("view"), "Estimate scan").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  const unresolved = requests.filter((url) => url.startsWith("api/widget?"));
  assert.equal(unresolved.length, 2);
  assert.ok(unresolved.every((url) => !url.includes("time_range_hours=")));

  range.value = "168";
  range.dispatchEvent({ type: "change" });
  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(requests.findLast((url) => url.startsWith("api/widget?")).includes("time_range_hours=168"));
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("mounted Traces, drill-down, and Ask preserve an unresolved non-168 server default", async (t) => {
  const requests = [];
  const traceId = "trace-default-72h";
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url, options = {}) => {
      const request = { url: String(url), options };
      requests.push(request);
      if (request.url.startsWith("api/dashboard")) {
        return response(503, { error: "temporarily unavailable" });
      }
      if (request.url.startsWith("api/traces?")) {
        return response(200, {
          data: [{ trace_id: traceId, start_ts: "2026-12-22T00:00:00Z", events: 1, error_events: 0 }],
        });
      }
      if (request.url.startsWith("api/trace?")) return response(200, { data: [] });
      if (request.url === "api/ask") {
        const body = JSON.parse(options.body);
        return response(200, {
          data: {
            question: body.question,
            answer: "72-hour server default",
            steps: [],
            sql: "SELECT 1",
            schema: [],
            rows: [],
            followups: [],
          },
        });
      }
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  await new Promise((resolve) => setTimeout(resolve, 0));
  const range = env.required.get("f-range");
  assert.equal(range.options.find((option) => option.value === range.value)?.textContent, "Server default");
  assert.ok(requests.some((request) => request.url.startsWith("api/traces?")));
  assert.ok(
    requests.filter((request) => request.url.startsWith("api/traces?")).every(
      (request) => !request.url.includes("time_range_hours="),
    ),
  );

  env.required.get("view").querySelectorAll("button").find((button) => button.title === traceId).click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(
    requests.filter((request) => request.url.startsWith("api/trace?")).every(
      (request) => !request.url.includes("time_range_hours="),
    ),
  );

  findButton(env.required.get("tabs"), "Ask").click();
  const askInput = env.required.get("view").querySelector('input[aria-label="Question about the agent_events table"]');
  askInput.value = "Use the configured default";
  findButton(env.required.get("view"), "Ask").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  const unresolvedAsk = JSON.parse(requests.findLast((request) => request.url === "api/ask").options.body);
  assert.equal("time_range_hours" in unresolvedAsk, false);
  assert.ok(env.required.get("view").textContent.includes("server default"));

  range.value = "168";
  range.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 300));

  findButton(env.required.get("tabs"), "Traces").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(requests.findLast((request) => request.url.startsWith("api/traces?")).url.includes("time_range_hours=168"));
  env.required.get("view").querySelectorAll("button").find((button) => button.title === traceId).click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(requests.findLast((request) => request.url.startsWith("api/trace?")).url.includes("time_range_hours=168"));

  findButton(env.required.get("tabs"), "Ask").click();
  const explicitAskInput = env.required.get("view").querySelector('input[aria-label="Question about the agent_events table"]');
  explicitAskInput.value = "Use seven days";
  findButton(env.required.get("view"), "Ask").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  const explicitAsk = JSON.parse(requests.findLast((request) => request.url === "api/ask").options.body);
  assert.equal(explicitAsk.time_range_hours, 168);
});

test("mounted Estimate adopts and reuses its returned 720-hour window", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-11-22T00:00:00Z", end: "2026-12-22T00:00:00Z" },
          estimated_bytes: 12_345_678,
        },
      });
    },
  });
  t.after(env.restore);

  findButton(env.required.get("view"), "Estimate scan").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  const range = env.required.get("f-range");
  assert.equal(range.value, "720");
  assert.equal(range.options.find((option) => option.value === range.value)?.textContent, "Last 30 days");
  findButton(env.required.get("view"), "Estimate scan").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  const widgetRequests = requests.filter((url) => url.startsWith("api/widget?"));
  assert.ok(!widgetRequests[0].includes("time_range_hours="));
  assert.ok(widgetRequests[1].includes("time_range_hours=720"));
});

test("mounted hash navigation makes an explicit placeholder range authoritative during a 503", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-12-15T00:00:00Z", end: "2026-12-22T00:00:00Z" },
        },
      });
    },
  });
  t.after(env.restore);

  env.location.hash = "#view=explore&range=168";
  env.window.dispatchEvent({ type: "hashchange" });
  assert.equal(
    env.required.get("f-range").options.some((option) => option.value === "server-default"),
    false,
  );
  const run = findButton(env.required.get("view"), "Run query");
  assert.ok(run);
  run.click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.ok(
    requests.some((url) => url.startsWith("api/widget?") && url.includes("time_range_hours=168")),
    "an explicit range=168 navigation must not be treated as the unresolved placeholder",
  );
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("mounted view-only hash navigation does not rescope an already loaded preset", async (t) => {
  const requests = [];
  const dashboard = mockDashboard(
    new Date("2026-12-15T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "day",
  );
  const env = await mount({
    hash: "#view=overview",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(200, { data: dashboard });
      return response(200, { data: [] });
    },
  });
  t.after(env.restore);

  assert.equal(requests.filter((url) => url.startsWith("api/dashboard")).length, 1);
  env.location.hash = "#view=traces&range=168";
  env.window.dispatchEvent({ type: "hashchange" });
  await new Promise((resolve) => setTimeout(resolve, 300));

  assert.equal(
    requests.filter((url) => url.startsWith("api/dashboard")).length,
    1,
    "changing only the view must not refresh the dashboard scope",
  );
});

test("mounted non-preset dashboard window is visible and not replaced by a view-only navigation", async (t) => {
  const requests = [];
  const dashboard = mockDashboard(
    new Date("2026-12-20T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=overview",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(200, { data: dashboard });
      return response(200, { data: [] });
    },
  });
  t.after(env.restore);

  assert.equal(env.required.get("f-range").value, "48");
  assert.equal(env.location.hash, "#view=overview", "a non-preset effective window must not serialize an unrestorable range");
  findButton(env.required.get("tabs"), "Traces").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(env.location.hash, "#view=traces");
  assert.ok(
    requests.some((url) => url.startsWith("api/traces?") && url.includes("time_range_hours=48")),
    "the view-only navigation must retain the effective 48-hour scope",
  );
});

test("mounted Traces keeps loaded rows when the 24-hour server default resolves", async (t) => {
  const dashboardRequest = deferred();
  const traceId = "trace-loaded-before-dashboard";
  let tracesRequests = 0;
  const dashboard = mockDashboard(
    new Date("2026-12-21T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard")) return dashboardRequest.promise;
      if (String(url).startsWith("api/traces?")) {
        tracesRequests++;
        if (tracesRequests > 1) return response(503, { error: "redundant request" });
        return response(200, {
          data: [{ trace_id: traceId, start_ts: "2026-12-22T00:00:00Z", events: 1, error_events: 0 }],
        });
      }
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
  dashboardRequest.resolve(response(200, { data: dashboard }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(tracesRequests, 1);
  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
  assert.ok(!env.required.get("view").textContent.includes("Trace list failed"));
});

test("mounted Traces refetches a failed server-default list when the dashboard resolves", async (t) => {
  const dashboardRequest = deferred();
  const traceId = "trace-after-default-recovery";
  const tracesRequests = [];
  const dashboard = mockDashboard(
    new Date("2026-12-21T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      const requestUrl = String(url);
      if (requestUrl.startsWith("api/dashboard")) return dashboardRequest.promise;
      if (requestUrl.startsWith("api/traces?")) {
        tracesRequests.push(requestUrl);
        if (tracesRequests.length === 1) return response(503, { error: "temporarily unavailable" });
        return response(200, {
          data: [{ trace_id: traceId, start_ts: "2026-12-22T00:00:00Z", events: 1, error_events: 0 }],
        });
      }
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(tracesRequests.length, 1);
  assert.ok(findButton(env.required.get("view"), "Retry"));

  dashboardRequest.resolve(response(200, { data: dashboard }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(tracesRequests.length, 2);
  assert.ok(tracesRequests[1].includes("time_range_hours=24"));
  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
  assert.equal(findButton(env.required.get("view"), "Retry"), undefined);
});

test("mounted Traces keeps an in-flight list when a non-preset server default resolves", async (t) => {
  const dashboardRequest = deferred();
  const tracesRequest = deferred();
  const traceId = "trace-in-flight-before-dashboard";
  let tracesRequests = 0;
  const dashboard = mockDashboard(
    new Date("2026-12-20T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard")) return dashboardRequest.promise;
      if (String(url).startsWith("api/traces?")) {
        tracesRequests++;
        return tracesRequest.promise;
      }
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  dashboardRequest.resolve(response(200, { data: dashboard }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  tracesRequest.resolve(response(200, {
    data: [{ trace_id: traceId, start_ts: "2026-12-22T00:00:00Z", events: 1, error_events: 0 }],
  }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(tracesRequests, 1);
  assert.equal(env.required.get("f-range").value, "48");
  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
});

test("mounted Estimate adopts its window without refetching loaded server-default traces", async (t) => {
  const traceId = "trace-before-estimate-window";
  const requests = [];
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      const requestUrl = String(url);
      requests.push(requestUrl);
      if (requestUrl.startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      if (requestUrl.startsWith("api/traces?")) {
        return response(200, {
          data: [{ trace_id: traceId, start_ts: "2026-12-22T00:00:00Z", events: 1, error_events: 0 }],
        });
      }
      if (requestUrl.startsWith("api/widget?")) {
        return response(200, {
          data: {
            spec: { v: 1, measure: "events", dimension: "time", filters: {} },
            rows: [],
            window: { start: "2026-11-22T00:00:00Z", end: "2026-12-22T00:00:00Z" },
            estimated_bytes: 12_345_678,
          },
        });
      }
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
  findButton(env.required.get("tabs"), "Explore").click();
  findButton(env.required.get("view"), "Estimate scan").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(env.required.get("f-range").value, "720");
  findButton(env.required.get("tabs"), "Traces").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  const tracesRequests = requests.filter((url) => url.startsWith("api/traces?"));
  assert.equal(tracesRequests.length, 1);
  assert.ok(!tracesRequests[0].includes("time_range_hours="));
  assert.ok(env.required.get("view").querySelectorAll("button").some((button) => button.title === traceId));
});

test("mounted Traces refetches after an explicit range change from the resolved default", async (t) => {
  const requests = [];
  const dashboard = mockDashboard(
    new Date("2026-12-21T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=traces",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(200, { data: dashboard });
      if (String(url).startsWith("api/traces?")) return response(200, { data: [] });
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  const range = env.required.get("f-range");
  range.value = "72";
  range.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 0));

  const tracesRequests = requests.filter((url) => url.startsWith("api/traces?"));
  assert.equal(tracesRequests.length, 2);
  assert.ok(tracesRequests[1].includes("time_range_hours=72"));
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("mounted dashboard default does not cancel an unresolved Explore query using that default", async (t) => {
  const dashboardRequest = deferred();
  const widgetRequest = deferred();
  const dashboard = mockDashboard(
    new Date("2026-12-21T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
  );
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard")) return dashboardRequest.promise;
      if (String(url).startsWith("api/widget?")) return widgetRequest.promise;
      throw new Error(`unexpected request: ${url}`);
    },
  });
  t.after(env.restore);

  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  dashboardRequest.resolve(response(200, { data: dashboard }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  widgetRequest.resolve(response(200, {
    data: {
      spec: { v: 1, measure: "events", dimension: "agent", filters: {} },
      rows: [{ dim: "kept-result", value: 1 }],
      window: { start: "2026-12-21T00:00:00Z", end: "2026-12-22T00:00:00Z" },
    },
  }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.ok(
    env.required.get("view").textContent.includes("kept-result"),
    "the unresolved query result must publish when the dashboard reveals the same default window",
  );
});

test("mounted Explore accepts a query_widget result without a window", async (t) => {
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "agent", filters: {} },
          rows: [{ dim: "legacy-result", value: 1 }],
        },
      });
    },
  });
  t.after(env.restore);

  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.ok(env.required.get("view").textContent.includes("legacy-result"));
  assert.ok(!env.required.get("view").textContent.includes("Query failed:"));
});

test("mounted Explore adopts the widget response window when the dashboard default is unresolved", async (t) => {
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-12-21T00:00:00Z", end: "2026-12-22T00:00:00Z" },
        },
      });
    },
  });
  t.after(env.restore);

  const run = findButton(env.required.get("view"), "Run query");
  assert.ok(run);
  run.click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(env.required.get("f-range").value, "24");
  assert.equal(env.location.hash, "#view=explore&range=24");
  findButton(env.required.get("view"), "Copy widget JSON").click();
  assert.equal(JSON.parse(env.clipboardWrites.at(-1)).time_range_hours, 24);
});

test("mounted Explore shows and reuses a non-preset widget response window", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, {
        data: {
          spec: { v: 1, measure: "events", dimension: "time", filters: {} },
          rows: [],
          window: { start: "2026-12-20T00:00:00Z", end: "2026-12-22T00:00:00Z" },
        },
      });
    },
  });
  t.after(env.restore);

  findButton(env.required.get("view"), "Run query").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.ok(env.required.get("view").textContent.includes("Window: last 2 days"));
  const range = env.required.get("f-range");
  assert.equal(range.value, "48");
  assert.equal(range.options.find((option) => option.value === "48")?.textContent, "Last 2 days");

  findButton(env.required.get("tabs"), "Traces").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(
    requests.some((url) => url.startsWith("api/traces?") && url.includes("time_range_hours=48")),
    "Traces must use the non-preset window shown in the selector",
  );
});

test("mounted unresolved standalone agent changes do not pin the placeholder range", async (t) => {
  const env = await mount({
    hash: "#view=traces&agent=reviewer",
    fetchImpl: async () => response(503, { error: "temporarily unavailable" }),
  });
  t.after(env.restore);

  const agent = env.required.get("f-agent");
  agent.value = "";
  agent.dispatchEvent({ type: "change" });
  assert.equal(env.location.hash, "#view=traces", "the unresolved 168-hour placeholder must be omitted");
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("mounted hash navigation exposes an unseen agent and scopes traces during a 503", async (t) => {
  const requests = [];
  const env = await mount({
    hash: "#view=explore",
    fetchImpl: async (url) => {
      requests.push(String(url));
      if (String(url).startsWith("api/dashboard")) return response(503, { error: "temporarily unavailable" });
      return response(200, { data: [] });
    },
  });
  t.after(env.restore);

  env.location.hash = "#view=traces&agent=unseen-agent";
  env.window.dispatchEvent({ type: "hashchange" });
  await new Promise((resolve) => setTimeout(resolve, 0));

  const agent = env.required.get("f-agent");
  assert.equal(agent.value, "unseen-agent");
  assert.deepEqual(agent.options.map((option) => option.value), ["", "unseen-agent"]);
  assert.ok(
    requests.some((url) => url.startsWith("api/traces?") && url.includes("agent=unseen-agent")),
    "the initial traces request must use the pending hash agent",
  );
  await new Promise((resolve) => setTimeout(resolve, 300));
});

test("embedded widget expires when the range duration changes", async (t) => {
  const env = await mount({ hash: "#view=explore", embedded: true });
  t.after(env.restore);

  const start = "2026-12-21T00:00:00Z";
  const end = "2026-12-22T00:00:00Z";
  const sameDuration = mockDashboard(
    new Date("2026-12-21T01:00:00Z"), new Date("2026-12-22T01:00:00Z"), "hour",
  );
  sameDuration.meta.bytes_processed = 42_000;
  globalThis.__callServerTool = async () => ({
    structuredContent: { data: sameDuration },
  });

  const app = globalThis.__mountedApp;
  app.ontoolresult({
    structuredContent: {
      data: {
        spec: { v: 1, measure: "events", dimension: "time" },
        rows: [],
        window: { start, end },
      },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 0));

  const view = env.required.get("view");
  const range = env.required.get("f-range");
  assert.equal(range.value, "24");
  assert.match(env.required.get("foot-note").textContent, /42 KB scanned/);
  assert.ok(view.textContent.includes("Window: last 24 h"));

  const newWindow = mockDashboard(
    new Date("2026-12-19T00:00:00Z"), new Date(end), "hour",
  );
  app.ontoolresult({ structuredContent: { data: newWindow } });

  assert.equal(range.value, "72");
  assert.equal(view.textContent.includes("Window: last 24 h"), false);
});

test("mounted embedded host push clears pending agent and adopts the host agent", async (t) => {
  const env = await mount({
    hash: "#view=traces&agent=stale-agent",
    embedded: true,
    fetchImpl: async () => { throw new Error("unexpected HTTP request"); },
  });
  t.after(env.restore);

  const toolCalls = [];
  globalThis.__callServerTool = async (call) => {
    toolCalls.push(call);
    return { structuredContent: { data: [] } };
  };

  const pushed = mockDashboard(
    new Date("2026-12-21T00:00:00Z"),
    new Date("2026-12-22T00:00:00Z"),
    "hour",
    "host-agent",
  );
  pushed.agentsList = ["other-agent"];
  globalThis.__mountedApp.ontoolresult({ structuredContent: { data: pushed } });
  await new Promise((resolve) => setTimeout(resolve, 0));

  const agent = env.required.get("f-agent");
  assert.equal(agent.value, "host-agent");
  assert.deepEqual(agent.options.map((option) => option.value), ["", "other-agent", "host-agent"]);
  assert.ok(!agent.options.some((option) => option.value === "stale-agent"));
  const tracesCall = toolCalls.find((call) => call.name === "list_traces");
  assert.ok(tracesCall, "host push must trigger list_traces with the adopted agent");
  assert.equal(tracesCall.arguments?.agent, "host-agent");
});

test("mounted embedded widget agent remains visible and clearable after metrics failure and range change", async (t) => {
  const env = await mount({
    hash: "#view=explore",
    embedded: true,
    fetchImpl: async () => { throw new Error("unexpected HTTP request"); },
  });
  t.after(env.restore);

  const toolCalls = [];
  globalThis.__callServerTool = async (call) => {
    toolCalls.push(call);
    if (call.name === "query_agent_metrics") throw new Error("metrics unavailable");
    return { structuredContent: { data: [] } };
  };

  globalThis.__mountedApp.ontoolresult({
    structuredContent: {
      data: {
        spec: { v: 1, measure: "events", dimension: "time", filters: { agent: "host-agent" } },
        rows: [],
        window: { start: "2026-12-21T00:00:00Z", end: "2026-12-22T00:00:00Z" },
      },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 0));

  const agent = env.required.get("f-agent");
  assert.equal(agent.value, "host-agent");
  assert.deepEqual(agent.options.map((option) => option.value), ["", "host-agent"]);
  const exploreAgent = env.required.get("view").querySelectorAll(".explore-field")
    .find((field) => field.children[0]?.textContent === "Agent")
    ?.querySelector("select");
  assert.equal(exploreAgent?.value, "host-agent");
  assert.deepEqual(exploreAgent?.options.map((option) => option.value), ["", "host-agent"]);

  const range = env.required.get("f-range");
  range.value = "72";
  range.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 300));
  findButton(env.required.get("tabs"), "Traces").click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  const scopedTraceCall = toolCalls.findLast((call) => call.name === "list_traces");
  assert.equal(scopedTraceCall?.arguments?.agent, "host-agent");

  agent.value = "";
  agent.dispatchEvent({ type: "change" });
  await new Promise((resolve) => setTimeout(resolve, 0));
  const clearedTraceCall = toolCalls.findLast((call) => call.name === "list_traces");
  assert.ok(clearedTraceCall);
  assert.equal("agent" in clearedTraceCall.arguments, false);
  await new Promise((resolve) => setTimeout(resolve, 300));
});
