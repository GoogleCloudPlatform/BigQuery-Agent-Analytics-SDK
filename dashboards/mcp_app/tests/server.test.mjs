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

// Integration tests: spawn the real server (mock data mode) and exercise the
// HTTP + MCP surfaces, including auth, Origin policy, and config validation.
import { isErrorEvent } from "../src/queries.js";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import http from "node:http";
import { after, before, test } from "node:test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");

// #636: Use OS-assigned ephemeral ports (PORT=0) and awaited process teardown
// so tests never collide on reused offsets or leave orphan servers behind.
function startServer(env = {}) {
  const child = spawn(process.execPath, ["--import", "tsx", "server.ts"], {
    cwd: root,
    env: { ...process.env, BQAA_MOCK: "1", PORT: "0", ...env },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let logs = "";
  let exited = false;
  let exitCode = null;
  const exitPromise = new Promise((resolve) => {
    child.once("exit", (code) => {
      exited = true;
      exitCode = code;
      resolve(code);
    });
  });
  child.stdout.on("data", (d) => (logs += d));
  child.stderr.on("data", (d) => (logs += d));
  return { child, logs: () => logs, exited: () => exited, exitCode: () => exitCode, exitPromise };
}

async function stopServer(srv) {
  if (!srv || srv.exited()) return;
  srv.child.kill("SIGTERM");
  let timer;
  try {
    await Promise.race([
      srv.exitPromise,
      new Promise((resolve) => {
        timer = setTimeout(() => {
          if (!srv.exited()) srv.child.kill("SIGKILL");
          resolve();
        }, 3000);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
  await srv.exitPromise;
}

async function waitForReady(srv, ms = 15_000) {
  const deadline = Date.now() + ms;
  let port = null;
  while (Date.now() < deadline) {
    if (srv.exited()) {
      throw new Error(`server exited early (code ${srv.exitCode()}): ${srv.logs()}`);
    }
    const m = /on http:\/\/[^:\s]+:(\d+)\/mcp/.exec(srv.logs());
    if (m) {
      port = Number(m[1]);
      break;
    }
    await new Promise((r) => setTimeout(r, 50));
  }
  if (!port) throw new Error(`server did not log a listening port: ${srv.logs()}`);
  const base = `http://127.0.0.1:${port}`;
  while (Date.now() < deadline) {
    if (srv.exited()) {
      throw new Error(`server exited before healthz (code ${srv.exitCode()}): ${srv.logs()}`);
    }
    try {
      const res = await fetch(`${base}/healthz`);
      if (res.ok) return { port, base };
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error(`server did not come up at ${base}: ${srv.logs()}`);
}

async function waitForLog(srv, pattern, ms = 5_000) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    if (pattern.test(srv.logs())) return;
    await new Promise((r) => setTimeout(r, 50));
  }
  assert.match(srv.logs(), pattern);
}

async function rpc(base, method, params, headers = {}) {
  const res = await fetch(`${base}/mcp`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      ...headers,
    },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
  });
  return { status: res.status, body: await res.json().catch(() => null) };
}

let BASE = "";
let main;

before(async () => {
  main = startServer({});
  ({ base: BASE } = await waitForReady(main));
});

after(async () => {
  await stopServer(main);
});

test("healthz reports ok and mock mode", async () => {
  const res = await fetch(`${BASE}/healthz`);
  const body = await res.json();
  assert.equal(body.ok, true);
  assert.equal(body.mock, true);
});

test("root serves the dashboard shell", async () => {
  const res = await fetch(BASE);
  const html = await res.text();
  assert.equal(res.status, 200);
  assert.match(html, /Agent Analytics/);
});

test("/api/dashboard returns the full payload and clamps hours", async () => {
  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=999999`);
  assert.equal(res.status, 200);
  const { data } = await res.json();
  assert.ok(data.overview);
  assert.ok(Array.isArray(data.timeseries));
  assert.ok(Array.isArray(data.topSessions));
  assert.ok(data.topSessions[0].trace_ids?.length, "sessions must carry drillable trace ids");
  const hours = (Date.parse(data.meta.end) - Date.parse(data.meta.start)) / 3_600_000;
  assert.ok(hours <= 2160 + 1, `hours clamped, got ${hours}`);
});

test("/api/trace validates trace_id and returns events", async () => {
  const bad = await fetch(`${BASE}/api/trace?trace_id=;drop`);
  assert.equal(bad.status, 400);
  const ok = await fetch(`${BASE}/api/trace?trace_id=abcd1234abcd1234`);
  assert.equal(ok.status, 200);
  const { data } = await ok.json();
  assert.ok(Array.isArray(data) && data.length > 0);
  assert.ok(data[0].event_type);
});

test("MCP initialize, tools/list, tools/call, resources/read", async () => {
  const init = await rpc(BASE, "initialize", {
    protocolVersion: "2025-06-18",
    capabilities: {},
    clientInfo: { name: "test", version: "0" },
  });
  assert.equal(init.status, 200);

  const tools = await rpc(BASE, "tools/list", {});
  const names = tools.body.result.tools.map((t) => t.name);
  for (const expected of ["get_trace", "query_agent_metrics", "show_agent_dashboard", "query_widget", "render_widget", "list_error_traces"]) {
    assert.ok(names.includes(expected), `missing tool ${expected}`);
  }
  const dash = tools.body.result.tools.find((t) => t.name === "show_agent_dashboard");
  assert.equal(dash._meta?.ui?.resourceUri, "ui://bqaa/dashboard.html");

  const call = await rpc(BASE, "tools/call", {
    name: "query_agent_metrics",
    arguments: { time_range_hours: 24 },
  });
  assert.ok(call.body.result.structuredContent?.data?.overview);

  const res = await rpc(BASE, "resources/read", { uri: "ui://bqaa/dashboard.html" });
  assert.match(res.body.result.contents[0].mimeType, /^text\/html/);
});

test("MCP rejects invalid tool arguments", async () => {
  const call = await rpc(BASE, "tools/call", {
    name: "query_agent_metrics",
    arguments: { time_range_hours: 0 },
  });
  const failed = call.body.error != null || call.body.result?.isError === true;
  assert.ok(failed, "expected an error for out-of-range hours");
});

test("bearer auth guards data endpoints when configured", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret" });
  try {
    const { base } = await waitForReady(srv);
    const noAuth = await fetch(`${base}/api/dashboard`);
    assert.equal(noAuth.status, 401);
    const wrongLen = await fetch(`${base}/api/dashboard`, {
      headers: { Authorization: "Bearer s3cret-longer-token" },
    });
    assert.equal(wrongLen.status, 401);
    const mcpNoAuth = await rpc(base, "tools/list", {});
    assert.equal(mcpNoAuth.status, 401);
    const withAuth = await fetch(`${base}/api/dashboard`, {
      headers: { Authorization: "Bearer s3cret" },
    });
    assert.equal(withAuth.status, 200);
    // RFC 7235 auth schemes are case-insensitive
    const lowerScheme = await fetch(`${base}/api/dashboard`, {
      headers: { Authorization: "bearer s3cret" },
    });
    assert.equal(lowerScheme.status, 200);
    // page shell stays reachable without auth (it holds no data)
    const page = await fetch(`${base}/`);
    assert.equal(page.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("cross-origin requests require an allowlisted Origin", async () => {
  const srv = startServer({ BQAA_ALLOWED_ORIGINS: "https://ok.example" });
  try {
    const { port, base } = await waitForReady(srv);
    const evil = await fetch(`${base}/api/dashboard`, {
      headers: { Origin: "https://evil.example" },
    });
    assert.equal(evil.status, 403);
    const ok = await fetch(`${base}/api/dashboard`, {
      headers: { Origin: "https://ok.example" },
    });
    assert.equal(ok.status, 200);
    assert.equal(ok.headers.get("access-control-allow-origin"), "https://ok.example");
    // no Origin header (server-to-server) passes
    const plain = await fetch(`${base}/api/dashboard`);
    assert.equal(plain.status, 200);
    // same-origin requests always pass (browsers send Origin on POSTs)
    const sameOrigin = await fetch(`${base}/api/dashboard`, {
      headers: { Origin: `http://localhost:${port}` },
    });
    assert.equal(sameOrigin.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("invalid BQAA_DEFAULT_HOURS fails fast at startup", async () => {
  const srv = startServer({ BQAA_DEFAULT_HOURS: "abc" });
  const code = await srv.exitPromise;
  assert.notEqual(code, 0);
  assert.match(srv.logs(), /Invalid BQAA_DEFAULT_HOURS/);
});

// ---- parity + differentiator surfaces

test("/api/widget runs a widget and validates inputs", async () => {
  const bad = await fetch(`${BASE}/api/widget?measure=nope&dimension=time`);
  assert.equal(bad.status, 400);
  const ok = await fetch(`${BASE}/api/widget?measure=events&dimension=agent&time_range_hours=24`);
  assert.equal(ok.status, 200);
  const { data } = await ok.json();
  assert.equal(data.spec.measure, "events");
  assert.ok(Array.isArray(data.rows) && data.rows.length > 0);
  assert.ok(data.rows[0].dim != null);
});

test("/api/widget dry_run returns an estimate and no rows", async () => {
  const res = await fetch(`${BASE}/api/widget?measure=total_tokens&dimension=model&dry_run=1`);
  const { data } = await res.json();
  assert.equal(data.dry_run, true);
  assert.equal(data.rows.length, 0);
  assert.ok(data.estimated_bytes > 0);
});

test("dashboard payload includes prev_overview, hitl, delegation, freshness", async () => {
  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=24`);
  const { data } = await res.json();
  assert.ok(data.prevOverview?.total_events > 0);
  assert.ok(Array.isArray(data.hitl) && data.hitl.length > 0);
  assert.ok(Array.isArray(data.delegation) && data.delegation.length > 0);
  assert.ok(data.overview.last_event_ts);
});

test("MCP exposes widget + error-trace tools; render_widget carries UI meta", async () => {
  const tools = await rpc(BASE, "tools/list", {});
  const byName = Object.fromEntries(tools.body.result.tools.map((t) => [t.name, t]));
  assert.ok(byName.query_widget);
  assert.ok(byName.list_error_traces);
  assert.equal(byName.render_widget?._meta?.ui?.resourceUri, "ui://bqaa/dashboard.html");

  const call = await rpc(BASE, "tools/call", {
    name: "query_widget",
    arguments: { measure: "p95_latency_ms", dimension: "agent", time_range_hours: 24 },
  });
  assert.ok(call.body.result.structuredContent?.data?.rows?.length > 0);

  const traces = await rpc(BASE, "tools/call", { name: "list_error_traces", arguments: {} });
  assert.ok(traces.body.result.structuredContent?.data?.length > 0);
  assert.match(traces.body.result.content[0].text, /trace/);
});

test("/api/ask answers via the conversational layer (mock) and validates input", async () => {
  const bad = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question: "hi" }),
  });
  assert.equal(bad.status, 400);
  const ok = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question: "Which tool fails most?" }),
  });
  assert.equal(ok.status, 200);
  const { data } = await ok.json();
  assert.ok(data.answer.length > 10);
  assert.ok(data.sql);
  assert.ok(Array.isArray(data.rows) && data.rows.length > 0);
});

test("MCP ask_data tool answers questions", async () => {
  const call = await rpc(BASE, "tools/call", {
    name: "ask_data",
    arguments: { question: "Which tool fails most?" },
  });
  const d = call.body.result.structuredContent?.data;
  assert.ok(d?.answer);
  assert.match(call.body.result.content[0].text, /failure|fail/i);
});

// ---- fresh-review fixes

test("concurrent MCP calls all succeed with request-local servers (#5)", async () => {
  const results = await Promise.all(
    Array.from({ length: 8 }, () =>
      rpc(BASE, "tools/call", { name: "query_agent_metrics", arguments: { time_range_hours: 24 } }),
    ),
  );
  for (const r of results) {
    assert.equal(r.status, 200);
    assert.ok(r.body?.result?.structuredContent?.data?.overview, "each concurrent call must return data");
  }
});

test("URL tokens are rejected; cookie login works (#6)", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret" });
  try {
    const { base } = await waitForReady(srv);
    // token in the URL must NOT authenticate
    const urlToken = await fetch(`${base}/api/dashboard?token=s3cret`);
    assert.equal(urlToken.status, 401);
    // wrong login rejected
    const badLogin = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: "nope" }),
    });
    assert.equal(badLogin.status, 401);
    // correct login issues an HttpOnly cookie that authenticates
    const login = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: "s3cret" }),
    });
    assert.equal(login.status, 204);
    const cookie = login.headers.get("set-cookie") ?? "";
    assert.match(cookie, /HttpOnly/);
    const withCookie = await fetch(`${base}/api/dashboard`, {
      headers: { Cookie: cookie.split(";")[0] },
    });
    assert.equal(withCookie.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("auth throttling guards /auth/login and Bearer/cookie routes per IP without global lockout (#636)", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret" });
  try {
    const { base } = await waitForReady(srv);
    // 1. Repeated failed /auth/login guesses from one IP hit 429 + Retry-After
    for (let i = 0; i < 5; i++) {
      const bad = await fetch(`${base}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Forwarded-For": "203.0.113.10" },
        body: JSON.stringify({ token: `wrong-${i}` }),
      });
      assert.equal(bad.status, 401, `attempt ${i + 1} should return 401`);
    }
    const throttledLogin = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Forwarded-For": "203.0.113.10" },
      body: JSON.stringify({ token: "s3cret" }),
    });
    assert.equal(throttledLogin.status, 429, "attempt 6 must be throttled with 429");
    assert.ok(Number(throttledLogin.headers.get("retry-after")) >= 1, "429 must include Retry-After");

    // 2. Repeated invalid Bearer / cookie guesses on /api/* & /mcp hit 429 on the same IP
    for (let i = 0; i < 5; i++) {
      const badBearer = await fetch(`${base}/api/dashboard`, {
        headers: { Authorization: `Bearer guess-${i}`, "X-Forwarded-For": "203.0.113.20" },
      });
      assert.equal(badBearer.status, 401);
    }
    const throttledApi = await fetch(`${base}/api/dashboard`, {
      headers: { Authorization: "Bearer s3cret", "X-Forwarded-For": "203.0.113.20" },
    });
    assert.equal(throttledApi.status, 429, "Bearer brute-force IP must be throttled on /api/*");
    assert.ok(Number(throttledApi.headers.get("retry-after")) >= 1);
    const throttledMcp = await rpc(base, "tools/list", {}, {
      Authorization: "Bearer s3cret",
      "X-Forwarded-For": "203.0.113.20",
    });
    assert.equal(throttledMcp.status, 429, "throttled IP must also be blocked on /mcp");

    // 2b. Cookie-only brute-force guesses (no Authorization header) also hit 429
    for (let i = 0; i < 5; i++) {
      const badCookie = await fetch(`${base}/api/dashboard`, {
        headers: { Cookie: `bqaa_token=wrong-cookie-${i}`, "X-Forwarded-For": "203.0.113.25" },
      });
      assert.equal(badCookie.status, 401);
    }
    const throttledCookie = await fetch(`${base}/api/dashboard`, {
      headers: { Cookie: "bqaa_token=s3cret", "X-Forwarded-For": "203.0.113.25" },
    });
    assert.equal(throttledCookie.status, 429, "cookie-only brute-force IP must be throttled with 429");
    assert.ok(Number(throttledCookie.headers.get("retry-after")) >= 1);

    // 3. Unrelated IPs failing many times must NEVER lock out a legitimate IP presenting the valid token
    for (let ipNum = 1; ipNum <= 7; ipNum++) {
      for (let i = 0; i < 5; i++) {
        await fetch(`${base}/auth/login`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Forwarded-For": `198.51.100.${ipNum}` },
          body: JSON.stringify({ token: "wrong" }),
        });
      }
    }
    const freshUser = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Forwarded-For": "192.0.2.55" },
      body: JSON.stringify({ token: "s3cret" }),
    });
    assert.equal(freshUser.status, 204, "unrelated failures must never lock out a fresh IP with a valid token");
  } finally {
    await stopServer(srv);
  }
});

test("BQAA_TRUST_PROXY=0 ignores spoofed X-Forwarded-For for auth throttling (#636)", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret", BQAA_TRUST_PROXY: "0" });
  try {
    const { base } = await waitForReady(srv);
    for (let i = 0; i < 5; i++) {
      const res = await fetch(`${base}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Forwarded-For": `198.51.100.${i + 1}` },
        body: JSON.stringify({ token: "wrong" }),
      });
      assert.equal(res.status, 401);
    }
    // Spoofing a new X-Forwarded-For still resolves to loopback socket IP when trust proxy = 0
    const blocked = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Forwarded-For": "198.51.100.99" },
      body: JSON.stringify({ token: "s3cret" }),
    });
    assert.equal(blocked.status, 429, "spoofed X-Forwarded-For cannot bypass throttle when BQAA_TRUST_PROXY=0");
  } finally {
    await stopServer(srv);
  }
});

test("auth throttle bounded-map eviction prefers non-throttled buckets over active lockouts (#636)", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret", BQAA_TEST_AUTH_MAX_IPS: "3" });
  try {
    const { base } = await waitForReady(srv);
    const failFrom = async (ip, n) => {
      for (let i = 0; i < n; i++) {
        const r = await fetch(`${base}/auth/login`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Forwarded-For": ip },
          body: JSON.stringify({ token: `wrong-${i}` }),
        });
        assert.equal(r.status, 401);
      }
    };
    const tryValidFrom = (ip) =>
      fetch(`${base}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Forwarded-For": ip },
        body: JSON.stringify({ token: "s3cret" }),
      });

    // 1. Lock out IP A (active lockout), then add two single-failure IPs B and C (map full at 3).
    await failFrom("203.0.113.1", 5);
    await failFrom("203.0.113.2", 1);
    await failFrom("203.0.113.3", 1);
    // 2. A flood of single-failure probe IPs must evict non-throttled buckets, NEVER active lockout IP A.
    for (let i = 4; i <= 10; i++) {
      await failFrom(`203.0.113.${i}`, 1);
    }
    assert.equal((await tryValidFrom("203.0.113.1")).status, 429, "active lockout must survive non-throttled probe churn");

    // 3. Once all cap slots hold active lockouts, active lockouts are NEVER evicted;
    //    further invalid attempts from untracked IPs fail closed with 429 + Retry-After,
    //    while valid credentials from untracked IPs still succeed.
    await failFrom("203.0.113.51", 5);
    await failFrom("203.0.113.52", 5);
    const saturatedFail = await fetch(`${base}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Forwarded-For": "203.0.113.53" },
      body: JSON.stringify({ token: "wrong" }),
    });
    assert.equal(saturatedFail.status, 429, "saturated lockout table must fail closed with 429 on invalid attempts");
    assert.ok(Number(saturatedFail.headers.get("retry-after")) >= 1);
    const saturatedBearerFail = await fetch(`${base}/api/dashboard`, {
      headers: { Authorization: "Bearer wrong", "X-Forwarded-For": "203.0.113.54" },
    });
    assert.equal(saturatedBearerFail.status, 429, "saturated lockout table must also fail closed on invalid Bearer auth");
    assert.equal((await tryValidFrom("203.0.113.53")).status, 204, "valid token from untracked IP must still succeed");
    for (const ip of ["203.0.113.1", "203.0.113.51", "203.0.113.52"]) {
      assert.equal((await tryValidFrom(ip)).status, 429, `saturated table must retain active lockout for ${ip}`);
    }
  } finally {
    await stopServer(srv);
  }
});

test("BQAA_TEST_AUTH_MAX_IPS is refused in production builds (#636)", async () => {
  const srv = startServer({
    NODE_ENV: "production",
    BQAA_HOST: "127.0.0.1",
    BQAA_MOCK: "true",
    BQAA_TEST_AUTH_MAX_IPS: "5",
  });
  try {
    const code = await srv.exitPromise;
    assert.notEqual(code, 0, "production build must refuse BQAA_TEST_AUTH_MAX_IPS");
    assert.match(srv.logs(), /BQAA_TEST_AUTH_MAX_IPS/);
  } finally {
    await stopServer(srv);
  }
});

test("boolean env flags accept both '1' and 'true' consistently (#636)", async () => {
  // 1. BQAA_MOCK=true allows production boot without BQAA_PROJECT, and BQAA_CA_DISABLED=true disables Ask
  const srvProd = startServer({
    NODE_ENV: "production",
    BQAA_HOST: "127.0.0.1",
    BQAA_MOCK: "true",
    BQAA_CA_DISABLED: "true",
  });
  try {
    const { base } = await waitForReady(srvProd);
    const health = await (await fetch(`${base}/healthz`)).json();
    assert.equal(health.mock, true, "BQAA_MOCK=true must enable mock mode even under NODE_ENV=production");
    const askRes = await fetch(`${base}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Top errors?" }),
    });
    assert.equal(askRes.status, 500);
    assert.match((await askRes.json()).error ?? "", /disabled/i, "BQAA_CA_DISABLED=true must disable Ask");
  } finally {
    await stopServer(srvProd);
  }

  // 2. Documented BQAA_CA_STRICT_SCOPE=1 spelling enforces strict scope through shared CaConfig
  const srvStrict = startServer({
    ...FAKE_ENV,
    BQAA_FAKE_CA: "unverified",
    BQAA_CA_STRICT_SCOPE: "1",
    GOOGLE_APPLICATION_CREDENTIALS: "/nonexistent/creds.json",
  });
  try {
    const { base } = await waitForReady(srvStrict);
    const res = await fetch(`${base}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Total rows?", time_range_hours: 24, agent: "coder" }),
    });
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.equal(data.scope?.verified, false);
    assert.deepEqual(data.steps, []);
    assert.equal(data.sql, null);
    assert.deepEqual(data.rows, []);
    assert.match(data.answer, /Scope enforcement blocked/);
  } finally {
    await stopServer(srvStrict);
  }
});

test("readiness reports the data backend; payload carries exact sums and truncation (#26,#7,#23)", async () => {
  const health = await fetch(`${BASE}/api/health`);
  assert.equal(health.status, 200);
  const h = await health.json();
  assert.equal(h.bigquery, "mock");

  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=24`);
  const { data } = await res.json();
  assert.ok(data.modelComparison[0].total_prompt_tokens > 0, "exact prompt-token sums required for cost");
  assert.ok(data.modelComparison[0].total_completion_tokens > 0);

  const trace = await fetch(`${BASE}/api/trace?trace_id=abcd1234abcd1234`);
  const t = await trace.json();
  assert.equal(typeof t.truncated, "boolean");
});

test("resources/read serves the built bundle, not the raw Vite shell", async () => {
  const res = await rpc(BASE, "resources/read", { uri: "ui://bqaa/dashboard.html" });
  const html = res.body.result.contents[0].text;
  assert.ok(!html.includes('src="/src/mcp-app.ts"'), "must serve the bundled dist, not the dev shell");
  assert.match(html, /viz-root/);
});

// ---- production BigQuery branches via the injectable fake client (#8)

const FAKE_ENV = { BQAA_MOCK: "", BQAA_PROJECT: "fake-proj", BQAA_FAKE_BQ: "ok" };

test("production path: real query pipeline succeeds, bills bytes, and caches (#8)", async () => {
  const srv = startServer(FAKE_ENV);
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.equal(data.meta.section_errors, undefined);
    assert.ok(data.meta.bytes_processed > 0, "bytes accounting must run");
    assert.equal(data.overview.total_events, 1000);
    assert.match(data.meta.source, /FAKE_BQ/, "synthetic data must be labeled as such (#3)");
    const again = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    const second = await again.json();
    assert.equal(second.data.meta.cache_hit, true, "healthy results are cacheable");
  } finally {
    await stopServer(srv);
  }
});

test("production path: partial failure reports the section and is NOT cached (#2)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "fail_one" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.match(data.meta.section_errors?.models ?? "", /synthetic models-section failure/);
    assert.ok(data.overview.total_events > 0, "healthy sections still render");
    // degraded results must not be served from cache: the retry re-executes
    const again = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    const second = await again.json();
    assert.notEqual(second.data.meta.cache_hit, true, "partial results must be evicted from cache");
  } finally {
    await stopServer(srv);
  }
});

test("production path: stalled job hits the deadline, is cancelled, and releases its slot (#9)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "stall", BQAA_QUERY_TIMEOUT_MS: "600" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.match(data.meta.section_errors?.overview ?? "", /timed out/);
    // the stalled job was cancelled and its slot released — the server keeps serving
    await waitForLog(srv, /FAKE_BQ_JOB_CANCELLED/);
    const widget = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(widget.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("budget below BigQuery's 10-query minimum fails fast at startup (#4)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_MAX_BYTES_BILLED: "10000000" });
  const code = await srv.exitPromise;
  assert.notEqual(code, 0);
  assert.match(srv.logs(), /Invalid BQAA_MAX_BYTES_BILLED/);
});

test("ask_data accepts bounded history (#16)", async () => {
  const call = await rpc(BASE, "tools/call", {
    name: "ask_data",
    arguments: {
      question: "What about the second-worst tool?",
      history: [{ question: "Which tool fails most?", answer: "fetch_invoice at 7.1%" }],
    },
  });
  assert.ok(call.body.result.structuredContent?.data?.answer);
});

// ---- fourth-review fixes

function rawRequest(port, { origin, host, path: reqPath = "/api/dashboard" }) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { hostname: "127.0.0.1", port, path: reqPath, method: "GET", setHost: false,
        headers: { Host: host, Origin: origin } },
      (res) => resolve(res.statusCode),
    );
    req.on("error", reject);
    req.end();
  });
}

test("forged Host matching Origin no longer passes as same-origin (#10)", async () => {
  const srv = startServer({ BQAA_ALLOWED_ORIGINS: "https://ok.example" });
  try {
    const { port } = await waitForReady(srv);
    // attacker forges BOTH Origin and Host to the same value → must be refused
    const forged = await rawRequest(port, { origin: "https://attacker.test", host: "attacker.test" });
    assert.equal(forged, 403);
    // the operator-configured canonical origin IS trusted
    const srv2 = startServer({ BQAA_CANONICAL_ORIGIN: "https://myapp.example" });
    try {
      const { base: base2 } = await waitForReady(srv2);
      const canonical = await fetch(`${base2}/api/dashboard`, {
        headers: { Origin: "https://myapp.example" },
      });
      assert.equal(canonical.status, 200);
    } finally {
      await stopServer(srv2);
    }
  } finally {
    await stopServer(srv);
  }
});

test("BQAA_FAKE_BQ is refused in production builds (#3)", async () => {
  const srv = startServer({ ...FAKE_ENV, NODE_ENV: "production" });
  const code = await srv.exitPromise;
  assert.notEqual(code, 0);
  assert.match(srv.logs(), /test-only/);
});

test("HTTP widget arguments share MCP validation (#4)", async () => {
  const badGranularity = await fetch(`${BASE}/api/widget?measure=events&dimension=time&granularity=weekly`);
  assert.equal(badGranularity.status, 400);
  const badLimit = await fetch(`${BASE}/api/widget?measure=events&dimension=agent&limit=abc`);
  assert.equal(badLimit.status, 400);
  const badDryRun = await fetch(`${BASE}/api/widget?measure=events&dimension=agent&dry_run=maybe`);
  assert.equal(badDryRun.status, 400);
  const trueDryRun = await fetch(`${BASE}/api/widget?measure=events&dimension=agent&dry_run=true`);
  assert.equal(trueDryRun.status, 200);
  const { data } = await trueDryRun.json();
  assert.equal(data.dry_run, true, "dry_run=true must be a dry run, not a billable query");
});

test("deadline covers job CREATION, not just polling (#1)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "stall_create", BQAA_QUERY_TIMEOUT_MS: "600" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.match(data.meta.section_errors?.overview ?? "", /timed out/);
    // slot released: subsequent work still runs
    const widget = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(widget.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("permanently hung creations hold their slots — the cap never lies (#5-r11)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "stall_create_all", BQAA_QUERY_TIMEOUT_MS: "600" });
  try {
    const { base } = await waitForReady(srv);
    // r21: refreshes RESERVE atomically and queue, so saturate the pool with
    // twenty weight-1 widgets whose creations hang forever
    await Promise.all(
      Array.from({ length: 20 }, () =>
        fetch(`${base}/api/widget?measure=events&dimension=agent`).then((r) => r.json()),
      ),
    );
    const probe = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(probe.status, 503);
    const body = await probe.json();
    assert.match(body.error ?? "", /busy/i, "request 21 must be refused");
    // and it STAYS refused — no timer may hand out slots the transport still holds
    await new Promise((r) => setTimeout(r, 1600));
    const again = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(again.status, 503);
    const againBody = await again.json();
    assert.match(againBody.error ?? "", /busy/i, "a timer valve must not defeat the cap");
  } finally {
    await stopServer(srv);
  }
});

test("a malformed auth cookie is an absent credential, never a 500 (#3-r12)", async () => {
  const srv = startServer({ BQAA_AUTH_TOKEN: "s3cret" });
  try {
    const { base } = await waitForReady(srv);
    const api = await fetch(`${base}/api/dashboard`, { headers: { Cookie: "bqaa_token=%" } });
    assert.equal(api.status, 401, "API route: undecodable cookie → unauthorized");
    const mcp = await rpc(base, "tools/list", {}, { Cookie: "bqaa_token=%" });
    assert.equal(mcp.status, 401, "MCP route: undecodable cookie → unauthorized");
    // a VALID cookie still authenticates
    const ok = await fetch(`${base}/api/dashboard`, { headers: { Cookie: "bqaa_token=s3cret" } });
    assert.equal(ok.status, 200);
  } finally {
    await stopServer(srv);
  }
});

test("two concurrent refreshes never trade panels for admission (#1-r20, #636)", async () => {
  // every creation is slow, so the two 11-job fan-outs genuinely overlap
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create_all", BQAA_QUERY_TIMEOUT_MS: "8000" });
  try {
    const { base } = await waitForReady(srv);
    const [resA, resB] = await Promise.all([
      fetch(`${base}/api/dashboard?time_range_hours=24`),
      fetch(`${base}/api/dashboard?time_range_hours=48`),
    ]);
    for (const [name, res] of [["first", resA], ["second", resB]]) {
      // #636: assert HTTP 200 and a populated payload FIRST so a 503 cannot slip past
      assert.equal(res.status, 200, `${name} refresh must return HTTP 200`);
      const resp = await res.json();
      assert.equal(resp.data?.overview?.total_events, 1000, `${name} refresh must carry populated overview data`);
      const errs = Object.values(resp.data?.meta?.section_errors ?? {});
      assert.equal(errs.length, 0, `${name} refresh must queue, not fail panels: ${errs.join("; ")}`);
    }
  } finally {
    await stopServer(srv);
  }
});

test("dashboard payload publishes explicit cost-truncation state (#1-r22)", async () => {
  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=24`);
  const { data } = await res.json();
  assert.equal(typeof data.cost_buckets_truncated, "boolean", "every consumer sees the flag");
  assert.equal(data.cost_buckets_truncated, false, "the small fake series is complete");
});

test("admission pressure answers 503 with Retry-After, never 500 (#2-r22)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "stall_create_all", BQAA_QUERY_TIMEOUT_MS: "600" });
  try {
    const { base } = await waitForReady(srv);
    // saturate the pool with twenty hung weight-1 widgets
    await Promise.all(
      Array.from({ length: 20 }, () =>
        fetch(`${base}/api/widget?measure=events&dimension=agent`).then((r) => r.json()),
      ),
    );
    const probe = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(probe.status, 503, "overload is retryable, not an internal error");
    assert.ok(Number(probe.headers.get("retry-after")) >= 1, "Retry-After is present");
    const body = await probe.json();
    assert.match(body.error ?? "", /busy/i);
  } finally {
    await stopServer(srv);
  }
});

test("Ask saturation answers 503 with Retry-After (#2-r23, hermetic via #3-r24)", async () => {
  // #3(r24): BQAA_FAKE_CA=slow holds each Ask slot ~1.5s WITHOUT touching
  // ADC or googleapis — the test is deterministic with no credentials at all
  const srv = startServer({
    ...FAKE_ENV,
    BQAA_FAKE_BQ: "ok",
    BQAA_FAKE_CA: "slow",
    GOOGLE_APPLICATION_CREDENTIALS: "/nonexistent/creds.json",
  });
  try {
    const { base } = await waitForReady(srv);
    const ask = () =>
      fetch(`${base}/api/ask`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: "Which tool fails most?" }),
      });
    const three = [ask(), ask(), ask()];
    await new Promise((r) => setTimeout(r, 150));
    const fourth = await ask();
    assert.equal(fourth.status, 503, "the fourth concurrent Ask is retryable overload");
    assert.ok(Number(fourth.headers.get("retry-after")) >= 1, "Retry-After present");
    const body = await fourth.json();
    assert.match(body.error ?? "", /busy/i);
    await Promise.all(three);
  } finally {
    await stopServer(srv);
  }
});

test("only the app tool claims rendering; data-only metrics stay neutral (#3-r23)", async () => {
  const dash = await rpc(BASE, "tools/call", { name: "show_agent_dashboard", arguments: { time_range_hours: 24 } });
  assert.match(dash.body.result.content[0].text, /will render the interactive dashboard/);
  const data = await rpc(BASE, "tools/call", { name: "query_agent_metrics", arguments: { time_range_hours: 24 } });
  assert.ok(
    !/will render/.test(data.body.result.content[0].text),
    "a data-only tool must not promise a rendered dashboard",
  );
});

test("public binds do not trust loopback origins (#2-r24)", async () => {
  const srv = startServer({
    ...FAKE_ENV,
    BQAA_FAKE_BQ: "ok",
    BQAA_HOST: "0.0.0.0",
    BQAA_ALLOWED_ORIGINS: "https://ok.example",
  });
  try {
    const { base } = await waitForReady(srv);
    const loopback = await fetch(`${base}/api/dashboard?time_range_hours=24`, {
      headers: { Origin: "http://localhost:7777" },
    });
    assert.equal(loopback.status, 403, "a publicly bound server must not trust forged loopback origins");
    const allowed = await fetch(`${base}/api/dashboard?time_range_hours=24`, {
      headers: { Origin: "https://ok.example" },
    });
    assert.equal(allowed.status, 200, "the allowlist still works");
  } finally {
    await stopServer(srv);
  }
});

test("loopback binds keep the local-development exemption (#2-r24)", async () => {
  // BASE binds 127.0.0.1 — localhost origins stay trusted for local dev
  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=24`, {
    headers: { Origin: "http://localhost:5173" },
  });
  assert.equal(res.status, 200);
});

test("model breakdown truncation is measured and published (#4-r24)", async () => {
  const res = await fetch(`${BASE}/api/dashboard?time_range_hours=24`);
  const { data } = await res.json();
  assert.equal(typeof data.models_truncated, "boolean", "every consumer sees the flag");
  assert.equal(data.models_truncated, false, "the small fake model list is complete");
});

test("a refresh queues behind mixed widget traffic — no failed panels (#1-r21, #636)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create_all", BQAA_QUERY_TIMEOUT_MS: "8000" });
  try {
    const { base } = await waitForReady(srv);
    // the exact round-21 repro: ten slow weight-1 widgets occupy half the
    // pool, then a dashboard needs 11 permits — it must WAIT and succeed,
    // never start a partial fan-out that fails arbitrary sections
    const widgets = Promise.all(
      Array.from({ length: 10 }, async () => {
        const res = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
        return { status: res.status, body: await res.json() };
      }),
    );
    await new Promise((r) => setTimeout(r, 150)); // widgets hold their slots
    const dashRes = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    // #636: assert HTTP 200 and populated overview BEFORE checking section_errors
    assert.equal(dashRes.status, 200, "queued dashboard refresh must return HTTP 200");
    const dash = await dashRes.json();
    assert.equal(dash.data?.overview?.total_events, 1000, "dashboard refresh must return populated data");
    const errs = Object.values(dash.data?.meta?.section_errors ?? {});
    assert.equal(errs.length, 0, `refresh must queue, not fail panels: ${errs.join("; ")}`);
    const widgetResults = await widgets;
    assert.ok(
      widgetResults.every((w) => w.status === 200 && Array.isArray(w.body.data?.rows)),
      "every widget completes too",
    );
  } finally {
    await stopServer(srv);
  }
});

test("malformed JSON keeps the API error contract (#19)", async () => {
  const res = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{not json",
  });
  assert.equal(res.status, 400);
  const body = await res.json();
  assert.match(body.error, /Malformed JSON/);
});

test("ask_data accepts scope arguments (#5)", async () => {
  const call = await rpc(BASE, "tools/call", {
    name: "ask_data",
    arguments: { question: "Which tool fails most?", time_range_hours: 24, agent: "coder" },
  });
  assert.ok(call.body.result.structuredContent?.data?.answer);
});

// ---- fifth-review merge gate

test("a job created after the deadline is cancelled and never polled (#1-r5)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create", BQAA_QUERY_TIMEOUT_MS: "600" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.match(data.meta.section_errors?.overview ?? "", /timed out/);
    await waitForLog(srv, /FAKE_BQ_JOB_CANCELLED/, 4_000);
    assert.ok(!srv.logs().includes("FAKE_BQ_LATE_POLL"), "late job must never be polled");
  } finally {
    await stopServer(srv);
  }
});

test("widget and trace results carry provenance; production without a project fails fast (#2-r5)", async () => {
  const srv = startServer(FAKE_ENV);
  try {
    const { base } = await waitForReady(srv);
    const widget = await (await fetch(`${base}/api/widget?measure=events&dimension=agent`)).json();
    assert.match(widget.data.source ?? "", /FAKE_BQ/);
    const trace = await (await fetch(`${base}/api/trace?trace_id=abcd1234abcd1234`)).json();
    assert.match(trace.source ?? "", /FAKE_BQ/);
  } finally {
    await stopServer(srv);
  }
  const bad = startServer({ BQAA_MOCK: "", BQAA_PROJECT: "", NODE_ENV: "production" });
  const code = await bad.exitPromise;
  assert.notEqual(code, 0);
  assert.match(bad.logs(), /BQAA_PROJECT is required in production/);
});

test("normal non-mock Ask POSTs are not falsely aborted after body parsing (#3-r5, #636)", async () => {
  // #636: stay 100% offline via BQAA_FAKE_CA instead of touching ambient credentials
  const srv = startServer({
    ...FAKE_ENV,
    BQAA_FAKE_CA: "fast",
    GOOGLE_APPLICATION_CREDENTIALS: "/nonexistent/creds.json",
  });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Which tool fails most?" }),
    });
    assert.equal(res.status, 200, "non-mock Ask POST must complete without false abort after body parsing");
    const body = await res.json();
    assert.ok(body.data?.answer, "Ask must return an answer");
    assert.ok(!/aborted/i.test(body.error ?? ""), `false abort: ${body.error}`);
  } finally {
    await stopServer(srv);
  }
});

test("BQAA_CA_STRICT_SCOPE=true withholds unverified Ask steps, SQL, queries, rows, and prose through askConversational (#636)", async () => {
  const srv = startServer({
    ...FAKE_ENV,
    BQAA_FAKE_CA: "unverified",
    BQAA_CA_STRICT_SCOPE: "true",
    GOOGLE_APPLICATION_CREDENTIALS: "/nonexistent/creds.json",
  });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Total rows?", time_range_hours: 24, agent: "coder" }),
    });
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.equal(data.scope?.verified, false);
    assert.deepEqual(data.steps, [], "strict mode must withhold unverified step summaries");
    assert.equal(data.sql, null, "strict mode must withhold unverified SQL");
    assert.deepEqual(data.queries, [], "strict mode must withhold unverified queries");
    assert.deepEqual(data.rows, [], "strict mode must withhold unverified rows");
    assert.deepEqual(data.schema, []);
    assert.deepEqual(data.followups, []);
    assert.match(data.answer, /Scope enforcement blocked/);
    const httpSerialized = JSON.stringify(data);
    assert.ok(!httpSerialized.includes("999999"), "unverified count must not leak in /api/ask");
    assert.ok(!httpSerialized.includes("other_agent"), "unverified step title must not leak in /api/ask");

    // Verify MCP ask_data tool withholds steps, SQL, and rows too
    const mcp = await rpc(base, "tools/call", {
      name: "ask_data",
      arguments: { question: "Total rows?", time_range_hours: 24, agent: "coder" },
    });
    assert.equal(mcp.status, 200);
    const mcpData = mcp.body.result.structuredContent?.data;
    const mcpText = mcp.body.result.content[0].text;
    assert.deepEqual(mcpData.steps, []);
    assert.equal(mcpData.sql, null);
    assert.deepEqual(mcpData.queries, []);
    assert.deepEqual(mcpData.rows, []);
    assert.ok(!mcpText.includes("Generated SQL"), "MCP text must not append withheld SQL");
    assert.ok(!mcpText.includes("999999") && !JSON.stringify(mcpData).includes("other_agent"));
  } finally {
    await stopServer(srv);
  }
});

test("failed dashboard section omits optional totals instead of publishing zeros (#636)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "fail_tools" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.match(data.meta.section_errors?.tools ?? "", /synthetic tools-section failure/);
    assert.equal(data.toolTotals, undefined, "failed tools section must omit toolTotals rather than publish zeros");
    assert.ok(data.latencyTotals !== undefined, "healthy sections still publish totals");
    assert.ok(data.hitlTotals !== undefined);
    assert.ok(data.delegationTotals !== undefined);
  } finally {
    await stopServer(srv);
  }
});

test("failed dashboard section with empty error message records a non-empty fallback (#636)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "fail_empty_err" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.equal(data.meta.section_errors?.tools, "query failed");
    assert.equal(data.toolTotals, undefined);
  } finally {
    await stopServer(srv);
  }
});

test("dashboard and summary expose pre-LIMIT window totals (#636)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "truncated_totals" });
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(res.status, 200);
    const { data } = await res.json();
    assert.equal(data.toolStats.length, 1);
    assert.equal(data.toolStats[0].failures, 0, "top-30 slice has 0 failures");
    assert.ok(!Object.keys(data.toolStats[0]).some((k) => k.startsWith("_window_")));
    assert.equal(data.toolTotals.total_calls, 102);
    assert.equal(data.toolTotals.failures, 2, "pre-LIMIT total captures unseen failing tool");
    assert.equal(data.toolTotals.slowest_tool, "quiet_slow_failing_tool");
    assert.equal(data.toolTotals.slowest_tool_origin, "mcp");
    assert.equal(data.toolTotals.slowest_p95_ms, 9500);
    assert.equal(data.toolTotals.worst_tool, "quiet_slow_failing_tool");
    assert.equal(data.toolTotals.worst_tool_origin, "mcp");
    assert.equal(data.toolTotals.total_groups, 31);
    assert.deepEqual(data.latencyTotals, { total_calls: 250, avg_total_ms: 320, avg_ttft_ms: 75, total_groups: 35 });
    assert.deepEqual(data.hitlTotals, { total_requests: 50, completed: 35, total_groups: 32 });
    assert.deepEqual(data.delegationTotals, { total_delegations: 88, total_pairs: 34 });

    const mcp = await rpc(base, "tools/call", { name: "show_agent_dashboard", arguments: { time_range_hours: 24 } });
    const summary = mcp.body.result.content[0].text;
    assert.match(summary, /highest tool failure rate: quiet_slow_failing_tool \(mcp\) at 100% of 2 calls/);
  } finally {
    await stopServer(srv);
  }
});

test("MCP text summaries sanitize newlines and cap producer-controlled strings (#636)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "hostile_names" });
  try {
    const { base } = await waitForReady(srv);
    const dash = await rpc(base, "tools/call", {
      name: "show_agent_dashboard",
      arguments: { time_range_hours: 24, agent: "alpha\n- FORGED AGENT LINE" },
    });
    const dashText = dash.body.result.content[0].text;
    assert.ok(!/\n- WARNING: forged line/.test(dashText), "model_id newline must not forge a summary line");
    assert.ok(!/[\u0085\u200b\u202e\u2060\u{E0041}]/u.test(dashText), "C1, zero-width, bidi, word-joiner, and tag chars must be stripped");
    assert.ok(dashText.isWellFormed(), "code-point truncation must never split UTF-16 surrogate pairs");
    assert.ok(!/\n- FORGED: 0 errors/.test(dashText), "tool_name newline must not forge a summary line");
    assert.ok(!/\n- FORGED_ORIGIN/.test(dashText), "tool_origin newline must not forge a summary line");
    assert.ok(!/\n- FORGED AGENT LINE/.test(dashText), "agent newline must not forge a summary line");

    const widget = await rpc(base, "tools/call", {
      name: "query_widget",
      arguments: { measure: "events", dimension: "agent", time_range_hours: 24 },
    });
    const widgetText = widget.body.result.content[0].text;
    assert.ok(!widgetText.includes("\n"), "widget summary must stay single-line");
    assert.ok(widgetText.includes("…"), "overlong dimension values must be capped");

    const traces = await rpc(base, "tools/call", { name: "list_traces", arguments: { time_range_hours: 24 } });
    const tracesLines = traces.body.result.content[0].text.split("\n");
    assert.equal(tracesLines.length, 2, "1 header + 1 trace row — crafted agents must not add lines");

    const errTraces = await rpc(base, "tools/call", { name: "list_error_traces", arguments: { time_range_hours: 24 } });
    const errLines = errTraces.body.result.content[0].text.split("\n");
    assert.equal(errLines.length, 2, "1 header + 1 error-trace row — crafted sample_errors must not add lines");
    assert.ok(errLines[1].includes("…"), "overlong sample_errors must be capped in text summary");
  } finally {
    await stopServer(srv);
  }
});

test("MCP client disconnect cancels stalled backend work (#11-r5)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "stall", BQAA_QUERY_TIMEOUT_MS: "60000" });
  try {
    const { base } = await waitForReady(srv);
    const ac = new AbortController();
    const call = fetch(`${base}/mcp`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream" },
      body: JSON.stringify({
        jsonrpc: "2.0", id: 1, method: "tools/call",
        params: { name: "query_agent_metrics", arguments: { time_range_hours: 24 } },
      }),
      signal: ac.signal,
    }).catch(() => null);
    await new Promise((r) => setTimeout(r, 300)); // let the stalled job start
    ac.abort();
    await call;
    await waitForLog(srv, /FAKE_BQ_JOB_CANCELLED/, 3_000);
  } finally {
    await stopServer(srv);
  }
});

test("the Ask disable flag outranks mock mode (#12-r5)", async () => {
  const srv = startServer({ BQAA_CA_DISABLED: "1" }); // mock mode
  try {
    const { base } = await waitForReady(srv);
    const res = await fetch(`${base}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Which tool fails most?" }),
    });
    assert.equal(res.status, 500);
    const body = await res.json();
    assert.match(body.error, /disabled/);
  } finally {
    await stopServer(srv);
  }
});

// ---- sixth-review merge items

test("disconnect during slow creation cancels the late job and never polls it (#6-r6)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create", BQAA_QUERY_TIMEOUT_MS: "60000" });
  try {
    const { base } = await waitForReady(srv);
    const ac = new AbortController();
    const req = fetch(`${base}/api/dashboard?time_range_hours=24`, { signal: ac.signal }).catch(() => null);
    await new Promise((r) => setTimeout(r, 300)); // creations in flight
    ac.abort();
    await req;
    await waitForLog(srv, /FAKE_BQ_JOB_CANCELLED/, 4_000);
    assert.ok(!srv.logs().includes("FAKE_BQ_LATE_POLL"), "a cancelled lifecycle must never poll");
  } finally {
    await stopServer(srv);
  }
});

test("abandoned creations keep counting against admission (#2-r6)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create_all", BQAA_QUERY_TIMEOUT_MS: "500" });
  try {
    const { base } = await waitForReady(srv);
    // r21: saturate with twenty weight-1 widgets — each times out at 500ms
    // leaving its slow creation pending in abandoned-creation accounting
    const saturating = Promise.all(
      Array.from({ length: 20 }, () =>
        fetch(`${base}/api/widget?measure=events&dimension=agent`).then((r) => r.json()),
      ),
    );
    await new Promise((r) => setTimeout(r, 700)); // deadlines fired, creations still pending
    const widget = await fetch(`${base}/api/widget?measure=tool_calls&dimension=tool`);
    const widgetBody = await widget.json();
    assert.match(widgetBody?.data ? "" : (widgetBody.error ?? ""), /busy/i, "abandoned creations must occupy the cap");
    await saturating;
    await new Promise((r) => setTimeout(r, 1600)); // abandoned creations settle
    // in this scenario every creation is slow, so the recovery probe itself
    // times out — recovery means it is ADMITTED (timeout), no longer refused (busy)
    const after = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    const afterBody = await after.json();
    assert.ok(!/busy/i.test(afterBody.error ?? ""), "admission must recover once abandoned work settles");
    assert.match(afterBody.error ?? "", /timed out|abandoned/, "the recovered slot runs and hits its own deadline");
  } finally {
    await stopServer(srv);
  }
});

test("an aborted dashboard pipeline is never reused by a retry (#3-r6)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create_all", BQAA_QUERY_TIMEOUT_MS: "5000" });
  try {
    const { base } = await waitForReady(srv);
    const ac = new AbortController();
    const first = fetch(`${base}/api/dashboard?time_range_hours=24`, { signal: ac.signal }).catch(() => null);
    await new Promise((r) => setTimeout(r, 200));
    ac.abort(); // last subscriber gone → pipeline aborted and evicted
    await first;
    const retry = await fetch(`${base}/api/dashboard?time_range_hours=24`);
    assert.equal(retry.status, 200);
    const { data } = await retry.json();
    assert.notEqual(data.meta.cache_hit, true, "retry must get a fresh pipeline, not the aborted one");
    assert.equal(data.overview.total_events, 1000, "fresh pipeline must produce real results");
  } finally {
    await stopServer(srv);
  }
});

// ---- seventh-review merge items

test("timed-out dry runs stay inside admission accounting (#2-r7)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_dry", BQAA_QUERY_TIMEOUT_MS: "500" });
  try {
    const { base } = await waitForReady(srv);
    // 20 slow dry runs: all time out at 500ms while creation stays pending
    const dryRuns = Array.from({ length: 20 }, () =>
      fetch(`${base}/api/widget?measure=events&dimension=agent&dry_run=true`).then((r) => r.json()),
    );
    await new Promise((r) => setTimeout(r, 700)); // deadlines fired, creations pending
    const probe = await (await fetch(`${base}/api/widget?measure=events&dimension=agent`)).json();
    assert.match(probe.error ?? "", /busy/i, "request 21 must be refused while abandoned dry runs count");
    await Promise.all(dryRuns);
    await new Promise((r) => setTimeout(r, 1200)); // abandoned creations settle
    const after = await fetch(`${base}/api/widget?measure=events&dimension=agent`);
    assert.equal(after.status, 200, "admission must recover after dry-run creations settle");
  } finally {
    await stopServer(srv);
  }
});

test("mock Ask is scope-consistent with explicit provenance (#7-r7)", async () => {
  const res = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question: "Which tool fails most?", time_range_hours: 24, agent: "coder" }),
  });
  const { data } = await res.json();
  assert.match(data.sql, /timestamp BETWEEN '/, "sample SQL must carry the actual window");
  assert.match(data.sql, /agent = 'coder'/, "sample SQL must carry the agent scope");
  assert.ok(!/INTERVAL 30 DAY/.test(data.sql), "fixed 30-day sample SQL must be gone when scoped");
  assert.equal(data.scope?.verified, true);
  assert.match(data.answer, /mock data/i, "sample provenance must be explicit");
});

// ---- eighth-review merge items

test("mock Ask values are scope-derived — disjoint scopes differ (#6-r8)", async () => {
  const askWith = async (body) => {
    const res = await fetch(`${BASE}/api/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: "Which tool fails most?", ...body }),
    });
    return (await res.json()).data;
  };
  const a = await askWith({ time_range_hours: 24, agent: "coder" });
  const b = await askWith({ time_range_hours: 720 });
  assert.notDeepEqual(a.rows, b.rows, "disjoint scopes must not return byte-identical sample rows");
  assert.match(a.sql, /agent = 'coder'/);
  assert.equal(a.scope?.verified, true);
});

test("a disconnected coalesced caller releases while the survivor completes (#4-r8)", async () => {
  const srv = startServer({ ...FAKE_ENV, BQAA_FAKE_BQ: "slow_create_all", BQAA_QUERY_TIMEOUT_MS: "5000" });
  try {
    const { base } = await waitForReady(srv);
    const ac = new AbortController();
    const doomed = fetch(`${base}/api/dashboard?time_range_hours=24`, { signal: ac.signal }).catch(() => "aborted");
    const survivor = fetch(`${base}/api/dashboard?time_range_hours=24`).then((r) => r.json());
    await new Promise((r) => setTimeout(r, 300));
    ac.abort(); // NOT the last subscriber — shared work must survive
    assert.equal(await doomed, "aborted");
    const { data } = await survivor;
    assert.equal(data.overview.total_events, 1000, "the surviving subscriber must still get real results");
  } finally {
    await stopServer(srv);
  }
});

// ---- trace explorer: list_traces is the tab's data source

test("list_traces returns summary rows consistent with trace drill-downs", async () => {
  const call = await rpc(BASE, "tools/call", { name: "list_traces", arguments: { time_range_hours: 720 } });
  const rows = call.body.result.structuredContent?.data;
  assert.ok(Array.isArray(rows) && rows.length > 0);
  for (const r of rows) {
    assert.equal(typeof r.trace_id, "string");
    assert.equal(typeof r.events, "number");
    assert.equal(typeof r.error_events, "number");
    assert.equal(typeof r.duration_ms, "number");
  }
  // errors_only keeps exactly the traces with errors
  const errs = await rpc(BASE, "tools/call", { name: "list_traces", arguments: { time_range_hours: 720, errors_only: true } });
  const errRows = errs.body.result.structuredContent?.data;
  assert.ok(errRows.length > 0 && errRows.length < rows.length, "errors_only must narrow the list");
  assert.ok(errRows.every((r) => r.error_events > 0));
  // each listed trace round-trips: get_trace shows the SAME error count
  const first = errRows[0];
  const trace = await rpc(BASE, "tools/call", { name: "get_trace", arguments: { trace_id: first.trace_id, time_range_hours: 720 } });
  const events = trace.body.result.structuredContent?.data?.events;
  const errCount = events.filter(isErrorEvent).length;
  assert.equal(errCount, first.error_events, "list and drill-down must agree");
});

test("GET /api/traces mirrors the tool", async () => {
  const res = await fetch(`${BASE}/api/traces?time_range_hours=720&errors_only=1`);
  assert.equal(res.status, 200);
  const body = await res.json();
  assert.ok(Array.isArray(body.data) && body.data.every((r) => r.error_events > 0));
  assert.ok(body.source, "payload carries provenance");
});

// ---- render_trace: the waterfall is model-invokable

test("every tool declares read-only annotations so hosts can skip confirmation", async () => {
  const tools = await rpc(BASE, "tools/list", {});
  const list = tools.body.result.tools;
  assert.equal(list.length, 9);
  for (const t of list) {
    assert.equal(t.annotations?.readOnlyHint, true, `${t.name} must be marked read-only`);
    assert.equal(t.annotations?.destructiveHint, false, `${t.name} must be marked non-destructive`);
  }
});

test("render_trace carries UI metadata and a renderable trace payload", async () => {
  const tools = await rpc(BASE, "tools/list", {});
  const rt = tools.body.result.tools.find((t) => t.name === "render_trace");
  assert.equal(rt?._meta?.ui?.resourceUri, "ui://bqaa/dashboard.html", "render_trace must declare the app UI");
  const call = await rpc(BASE, "tools/call", {
    name: "render_trace",
    arguments: { trace_id: "abcd1234abcd1234" },
  });
  const d = call.body.result.structuredContent?.data;
  assert.equal(d?.trace_id, "abcd1234abcd1234", "payload must identify the trace for the UI");
  assert.ok(Array.isArray(d?.events) && d.events.length > 0);
  assert.equal(typeof d?.truncated, "boolean");
  assert.match(call.body.result.content[0].text, /Compatible MCP App hosts will render the waterfall/);
});

test("render_trace payload carries the requested window so the UI adopts it (#1-r9)", async () => {
  const call = await rpc(BASE, "tools/call", {
    name: "render_trace",
    arguments: { trace_id: "abcd1234abcd1234", time_range_hours: 72 },
  });
  const d = call.body.result.structuredContent?.data;
  assert.equal(d?.time_range_hours, 72, "non-default window must ride along with the trace");
  const dflt = await rpc(BASE, "tools/call", {
    name: "render_trace",
    arguments: { trace_id: "abcd1234abcd1234" },
  });
  assert.equal(typeof dflt.body.result.structuredContent?.data?.time_range_hours, "number", "default window is explicit, not implied");
});
