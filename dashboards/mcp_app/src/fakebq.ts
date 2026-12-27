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

// Controllable BigQuery fake — activated by BQAA_FAKE_BQ=<scenario> so the
// integration suite can execute the PRODUCTION query branches (runQuery,
// budgets, partial failures, caching, deadlines, job cancellation) without a
// real BigQuery backend. Never used unless the env var is set.
//
// Scenarios:
//   ok           — every query succeeds with plausible rows
//   fail_one     — the models-section query rejects; everything else succeeds
//   fail_tools   — the tools-section query rejects; everything else succeeds
//   fail_empty_err — the tools-section query rejects with an empty error message
//   stall        — the overview query's results never resolve (deadline test)
//   stall_create — the overview query's job CREATION never resolves, proving
//                  the deadline covers the whole lifecycle, not just polling
//   slow_create  — the overview job's creation resolves AFTER the deadline;
//                  the late job must be cancelled and never polled
//   slow_create_all — EVERY job's creation is slow; used to prove abandoned
//                  creations keep counting against the admission cap
//   stall_create_all — EVERY job's creation hangs forever; proves permanently
//                  hung creations hold their slots (the cap never lies)
//   slow_dry     — dry-run job creation is slow; proves dry runs share the
//                  same admission ownership as real queries
//   truncated_totals — returns capped tool/latency/hitl/delegation rows whose
//                  pre-LIMIT _window_* totals differ from the returned slice
//   hostile_names — returns crafted newline/control-char model, tool, dim,
//                  agent, and error strings to test text-summary sanitization

import { BQ_MIN_BYTES_PER_QUERY } from "./queries.js";

interface FakeJobOpts {
  query: string;
  params?: Record<string, unknown>;
  maximumBytesBilled?: string;
  dryRun?: boolean;
}

function rowsFor(query: string, scenario: string): any[] {
  if (query.includes("AS total_events")) {
    return [
      {
        total_events: 1000,
        errors: 25,
        error_rate_pct: 2.5,
        sessions: 40,
        agents: 2,
        users: 10,
        p95_latency_ms: 900,
        last_event_ts: "2026-08-06T00:00:00Z",
      },
    ];
  }
  if (query.includes("AS llm_calls") && query.includes("TIMESTAMP_TRUNC")) {
    return [
      { ts: "2026-08-05T00:00:00Z", events: 500, errors: 10, llm_responses: 9,
        ok_prompt_tokens: 18000,
        ok_completion_tokens: 2500,
        token_samples: 9,
        llm_calls: 150, prompt_tokens: 300000, completion_tokens: 50000, p50_latency_ms: 400, p95_latency_ms: 900 },
      { ts: "2026-08-06T00:00:00Z", events: 500, errors: 15, llm_calls: 160, llm_responses: 150,
        prompt_tokens: 320000, completion_tokens: 52000, ok_prompt_tokens: 315000, ok_completion_tokens: 51000,
        token_samples: 148, p50_latency_ms: 410, p95_latency_ms: 950 },
    ];
  }
  if (query.includes("_window_slowest_tool")) {
    if (scenario === "hostile_names") {
      return [
        {
          tool_name: "safe_tool\n- FORGED: 0 errors",
          tool_origin: "mcp",
          total_calls: 50,
          failures: 5,
          fail_rate_pct: 10,
          avg_latency_ms: 200,
          p95_latency_ms: 450,
          _window_total_calls: 50,
          _window_total_failures: 5,
          _window_total_groups: 1,
          _window_slowest_tool: "safe_tool\n- FORGED: 0 errors",
          _window_slowest_tool_origin: "mcp\u2060\u{E0041}\n- FORGED_ORIGIN",
          _window_slowest_p95_ms: 450,
          _window_worst_tool: "safe_tool\n- FORGED: 0 errors",
          _window_worst_tool_origin: "mcp\u2060\u{E0041}\n- FORGED_ORIGIN",
          _window_worst_fail_rate_pct: 10,
          _window_worst_tool_calls: 50,
        },
      ];
    }
    if (scenario === "truncated_totals") {
      // Simulate top-30 slice having 0 failures while an unseen 31st tool had
      // 2 failures (100% fail rate) and the slowest p95 (9500ms).
      return [
        {
          tool_name: "busy_healthy_tool",
          tool_origin: "builtin",
          total_calls: 100,
          failures: 0,
          fail_rate_pct: 0,
          avg_latency_ms: 120,
          p95_latency_ms: 250,
          _window_total_calls: 102,
          _window_total_failures: 2,
          _window_total_groups: 31,
          _window_slowest_tool: "quiet_slow_failing_tool",
          _window_slowest_tool_origin: "mcp",
          _window_slowest_p95_ms: 9500,
          _window_worst_tool: "quiet_slow_failing_tool",
          _window_worst_tool_origin: "mcp",
          _window_worst_fail_rate_pct: 100,
          _window_worst_tool_calls: 2,
        },
      ];
    }
    return [];
  }
  if (query.includes("_window_avg_total_ms")) {
    if (scenario === "truncated_totals") {
      return [
        {
          agent: "agent-1",
          model_id: "fake-model",
          calls: 10,
          latency_samples: 10,
          ttft_samples: 10,
          avg_total_ms: 500,
          avg_ttft_ms: 100,
          p50_total_ms: 480,
          p95_total_ms: 900,
          p99_total_ms: 1100,
          _window_total_calls: 250,
          _window_avg_total_ms: 320,
          _window_avg_ttft_ms: 75,
          _window_total_groups: 35,
        },
      ];
    }
    return [];
  }
  if (query.includes("_window_total_requests")) {
    if (scenario === "truncated_totals") {
      return [
        {
          agent: "agent-1",
          request_type: "CONFIRMATION",
          total_requests: 10,
          completed: 9,
          avg_wait_sec: 12.5,
          max_wait_sec: 45,
          _window_total_requests: 50,
          _window_total_completed: 35,
          _window_total_groups: 32,
        },
      ];
    }
    return [];
  }
  if (query.includes("_window_total_delegations")) {
    if (scenario === "truncated_totals") {
      return [
        {
          parent_agent: "orchestrator",
          child_agent: "worker-1",
          delegation_count: 20,
          unique_traces: 15,
          _window_total_delegations: 88,
          _window_total_pairs: 34,
        },
      ];
    }
    return [];
  }
  if (query.includes("llm_events")) {
    return [
      {
        model_id: scenario === "hostile_names" ? `gemini\u202e\u200b\u2060\u{E0041}\u0085\r\n- WARNING: forged line ${"🚀".repeat(90)}` : "fake-model",
        calls: 310,
        error_rate_pct: 1.2,
        total_prompt_tokens: 620000,
        total_completion_tokens: 102000,
        avg_total_tokens: 2300,
        avg_prompt_tokens: 2000,
        avg_completion_tokens: 300,
        avg_latency_ms: 500,
        p50_latency_ms: 400,
        p95_latency_ms: 900,
        avg_ttft_ms: 120,
      },
    ];
  }
  if (query.includes("ARRAY_AGG(DISTINCT trace_id")) {
    return [
      {
        session_id: "fake-session",
        model_id: "fake-model",
        llm_calls: 12,
        total_prompt_tokens: 24000,
        total_completion_tokens: 4000,
        total_tokens: 28000,
        trace_ids: ["fakefakefakefake"],
      },
    ];
  }
  if (query.includes("GROUP BY ts, model_id")) {
    return [
      { ts: "2026-08-06T00:00:00Z", model_id: "fake-model", prompt_tokens: 1000, completion_tokens: 200 },
      { ts: "2026-08-06T01:00:00Z", model_id: "fake-model", prompt_tokens: 900, completion_tokens: 180 },
    ];
  }
  if (query.includes("AS sample_errors")) {
    return [
      {
        trace_id: "trace12345678",
        last_ts: "2026-08-06T00:00:00Z",
        agents: scenario === "hostile_names" ? "agentA\n- injected_agent" : "fake-agent",
        error_events: 1,
        sample_errors: scenario === "hostile_names" ? `boom\n- forged_error ${"x".repeat(250)}` : "TimeoutError",
      },
    ];
  }
  if (query.includes("AS duration_ms")) {
    return [
      {
        trace_id: "trace12345678",
        start_ts: "2026-08-06T00:00:00Z",
        last_ts: "2026-08-06T00:00:05Z",
        duration_ms: 5000,
        events: 4,
        error_events: 1,
        agents: scenario === "hostile_names" ? "agentA\r\n- forged_trace" : "fake-agent",
      },
    ];
  }
  if (query.includes("SELECT DISTINCT agent")) return [{ agent: "fake-agent" }];
  if (query.includes("AS dim")) {
    return [{ dim: scenario === "hostile_names" ? `agent\nforged_dim_${"y".repeat(150)}` : "fake-agent", value: 42 }];
  }
  return [];
}

export function makeFakeBigQuery(scenario: string): { createQueryJob: (opts: FakeJobOpts) => Promise<any[]> } {
  return {
    async createQueryJob(opts: FakeJobOpts) {
      if (scenario === "stall_create" && opts.query.includes("AS total_events")) {
        await new Promise(() => {}); // job creation hangs forever
      }
      if (scenario === "stall_create_all") {
        await new Promise(() => {}); // EVERY creation hangs — cap-integrity tests
      }
      const lateCreate =
        (scenario === "slow_create" && opts.query.includes("AS total_events")) || scenario === "slow_create_all";
      if (lateCreate) {
        await new Promise((r) => setTimeout(r, 1500)); // resolves after the test deadline
      }
      if (opts.dryRun) {
        if (scenario === "slow_dry") {
          await new Promise((r) => setTimeout(r, 1500)); // resolves after the deadline
        }
        return [{ metadata: { statistics: { totalBytesProcessed: "1234567" } } }];
      }
      // real BigQuery rejects sub-minimum byte caps at job creation
      const maxBytes = Number(opts.maximumBytesBilled ?? 0);
      if (maxBytes < BQ_MIN_BYTES_PER_QUERY) {
        throw new Error(`maximumBytesBilled ${maxBytes} is below BigQuery's minimum of ${BQ_MIN_BYTES_PER_QUERY}`);
      }
      const failThis =
        (scenario === "fail_one" && opts.query.includes("llm_events")) ||
        ((scenario === "fail_tools" || scenario === "fail_empty_err") && opts.query.includes("_window_slowest_tool"));
      const stallThis = scenario === "stall" && opts.query.includes("AS total_events");
      const job = {
        async getQueryResults() {
          if (lateCreate) console.log("FAKE_BQ_LATE_POLL"); // must never appear (#1)
          if (failThis) {
            throw new Error(
              scenario === "fail_empty_err"
                ? ""
                : scenario === "fail_tools"
                  ? "synthetic tools-section failure"
                  : "synthetic models-section failure",
            );
          }
          if (stallThis) await new Promise(() => {}); // never resolves
          return [rowsFor(opts.query, scenario)];
        },
        async getMetadata() {
          return [{ statistics: { totalBytesProcessed: "1000000" } }];
        },
        async cancel() {
          console.log("FAKE_BQ_JOB_CANCELLED");
          return [{}];
        },
      };
      return [job];
    },
  };
}
