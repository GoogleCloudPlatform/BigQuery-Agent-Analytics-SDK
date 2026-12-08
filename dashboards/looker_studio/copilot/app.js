/**
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     https://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/**
 * Looker Studio Copilot preview: a prompt-driven dashboard over `agent_events`.
 *
 * Everything runs in the browser. The prompt parser is rule-based keyword
 * matching, not a language model. The dashboard reads either the built-in
 * synthetic sample or rows the user imports, and never connects to BigQuery or
 * Looker Studio: the SQL dialog renders queries for the user to run.
 */
(() => {
  'use strict';

  const DAY_MS = 86400000;

  // ---------------------------------------------------------------------------
  // Theme
  // ---------------------------------------------------------------------------
  const prefersDark = window.matchMedia &&
      window.matchMedia('(prefers-color-scheme: dark)').matches;
  let currentTheme = prefersDark ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', currentTheme);

  // ---------------------------------------------------------------------------
  // Synthetic sample of agent_events rows
  // ---------------------------------------------------------------------------
  const CHART_COLORS = [
    'var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)',
    'var(--chart-4)', 'var(--chart-5)', 'var(--chart-6)',
  ];

  const SAMPLE_AGENTS = [
    'root_agent', 'sql_generator_agent', 'schema_retriever_agent',
    'chart_composer_agent', 'time_semantics_agent', 'eval_judge_agent',
  ];
  const SAMPLE_MODELS = ['llm-pro', 'llm-standard', 'llm-fast', 'llm-lite'];
  const SAMPLE_TOOLS = [
    'run_bigquery_sql', 'get_table_schema', 'dry_run_query',
    'search_glossary', 'render_chart', 'lookup_order',
  ];
  const SAMPLE_END_MS = Date.UTC(2026, 6, 16);  // 2026-07-16

  const MODEL_LATENCY_MS = {
    'llm-pro': 2300, 'llm-standard': 1300, 'llm-fast': 800, 'llm-lite': 600,
  };
  const TOOL_LATENCY_MS = {
    run_bigquery_sql: 1800, get_table_schema: 300, dry_run_query: 600,
    search_glossary: 450, render_chart: 250, lookup_order: 350,
  };
  const TOOL_ERRORS = [
    '403 Access Denied: caller lacks bigquery.tables.getData on the table',
    'DEADLINE_EXCEEDED: tool call exceeded the 30s timeout',
    'Syntax error: Unrecognized name: gross_margin_pct',
    'Not found: Table my-project:retail.returns was not found',
  ];
  const LLM_ERRORS = [
    '429 RESOURCE_EXHAUSTED: model quota exceeded',
    'DEADLINE_EXCEEDED: model response timed out',
  ];

  function mulberry32(seed) {
    let a = seed >>> 0;
    return function() {
      a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function generateSampleEvents() {
    const rand = mulberry32(20260716);
    const pick = (list, skew) => list[Math.min(
        list.length - 1, Math.floor(Math.pow(rand(), skew) * list.length))];
    const hex = (n) => (n >>> 0).toString(16).padStart(8, '0');
    const rows = [];
    let seq = 0;

    for (let day = 0; day < 30; day++) {
      const dayStart = SAMPLE_END_MS - (29 - day) * DAY_MS;
      const weekday = new Date(dayStart).getUTCDay();
      const weekend = weekday === 0 || weekday === 6;
      const incident = day === 21 || day === 22;
      const sessions = Math.round(
          (14 + day * 0.5) * (weekend ? 0.6 : 1) * (0.85 + rand() * 0.3));

      for (let s = 0; s < sessions; s++) {
        const userId = 'user-' +
            String(1 + Math.floor(Math.pow(rand(), 1.6) * 24)).padStart(3, '0');
        const agent = pick(SAMPLE_AGENTS, 1.2);
        const sessionId = 'sess-' + hex(++seq * 2654435761);
        let clock = dayStart + Math.floor(rand() * (DAY_MS - 3600000));
        const invocations = 1 + Math.floor(rand() * 3);

        for (let inv = 0; inv < invocations; inv++) {
          const invocationId = 'inv-' + hex(++seq * 2246822519);
          const traceId = 'trace-' + hex(++seq * 3266489917);
          const emit = (eventType, fields) => {
            clock += 40 + Math.floor(rand() * 400);
            const iso = new Date(clock).toISOString();
            rows.push(Object.assign({
              timestamp: iso,
              event_date: iso.slice(0, 10),
              event_type: eventType,
              agent,
              model: '',
              tool: '',
              user_id: userId,
              session_id: sessionId,
              invocation_id: invocationId,
              trace_id: traceId,
              span_id: 'span-' + hex(++seq * 2654435761),
              status: 'OK',
              error_message: '',
              is_truncated: false,
              total_ms: null,
              ttft_ms: null,
              prompt_tokens: null,
              cached_tokens: null,
              candidates_tokens: null,
              thoughts_tokens: null,
              total_tokens: null,
            }, fields));
          };

          emit('USER_MESSAGE_RECEIVED', {});
          emit('AGENT_STARTING', {});
          let agentMs = 0;
          const steps = 1 + Math.floor(rand() * 3);

          for (let step = 0; step < steps; step++) {
            const model = pick(SAMPLE_MODELS, 1.1);
            emit('LLM_REQUEST', {model});
            if (rand() < (incident ? 0.08 : 0.03)) {
              const ms = Math.round(4000 + rand() * 8000);
              agentMs += ms;
              emit('LLM_ERROR', {
                model,
                status: 'ERROR',
                error_message: LLM_ERRORS[Math.floor(rand() * LLM_ERRORS.length)],
                total_ms: ms,
              });
              break;
            }
            const agentFactor = agent === 'sql_generator_agent' ? 1.35 :
                agent === 'eval_judge_agent'                    ? 1.25 :
                agent === 'schema_retriever_agent'              ? 0.75 :
                                                                  1.0;
            const totalMs = Math.round(MODEL_LATENCY_MS[model] * agentFactor *
                (incident ? 1.35 : 1) * (0.55 + rand() * 1.1));
            const promptTokens = Math.round((1200 + rand() * 5000) *
                (agent === 'schema_retriever_agent' ? 1.4 : 1));
            const cacheShare = (model === 'llm-pro' || model === 'llm-standard') ?
                0.35 + rand() * 0.35 :
                0.2 + rand() * 0.3;
            const cachedTokens = Math.round(promptTokens * cacheShare);
            const candidatesTokens = Math.round(200 + rand() * 1100);
            const thoughtsTokens = model === 'llm-pro' ?
                Math.round(400 + rand() * 1100) :
                model === 'llm-standard' ? Math.round(100 + rand() * 400) : 0;
            agentMs += totalMs;
            emit('LLM_RESPONSE', {
              model,
              total_ms: totalMs,
              ttft_ms: Math.round(totalMs * (0.18 + rand() * 0.22)),
              prompt_tokens: promptTokens,
              cached_tokens: cachedTokens,
              candidates_tokens: candidatesTokens,
              thoughts_tokens: thoughtsTokens,
              total_tokens: promptTokens + candidatesTokens + thoughtsTokens,
              is_truncated: rand() < 0.03,
            });

            if (step < steps - 1 || rand() < 0.6) {
              const tool = pick(SAMPLE_TOOLS, 1.0);
              emit('TOOL_STARTING', {tool});
              const toolMs = Math.round(TOOL_LATENCY_MS[tool] *
                  (incident ? 1.5 : 1) * (0.5 + rand() * 1.2));
              agentMs += toolMs;
              if (rand() < (incident ? 0.2 : 0.07)) {
                emit('TOOL_ERROR', {
                  tool,
                  status: 'ERROR',
                  error_message:
                      TOOL_ERRORS[Math.floor(rand() * TOOL_ERRORS.length)],
                  total_ms: toolMs + 900,
                });
              } else {
                emit('TOOL_COMPLETED', {tool, total_ms: toolMs});
              }
            }
          }
          emit('AGENT_COMPLETED', {total_ms: agentMs});
          clock += 30000 + Math.floor(rand() * 600000);
        }
      }
    }
    rows.sort((a, b) => b.timestamp.localeCompare(a.timestamp));
    return rows;
  }

  // ---------------------------------------------------------------------------
  // Metrics, dimensions, and Looker Studio page templates
  // ---------------------------------------------------------------------------
  const DIMENSIONS = {
    event_date: 'Date',
    agent: 'Agent',
    model: 'Model',
    tool: 'Tool',
    event_type: 'Event type',
    user_id: 'User',
    status: 'Status',
  };

  // A failed call, in SQL: an *_ERROR event, or a response or tool call
  // logged with an ERROR status. The temp table upper-cases status. This is
  // the same rule as isErrorRow() on the page.
  const FAILED_TOOL_SQL = '(event_type = \'TOOL_ERROR\' OR ' +
      '(event_type = \'TOOL_COMPLETED\' AND status = \'ERROR\'))';
  // Cross-filter key for "failed calls only": rows matching isErrorRow() on
  // the page and FAILED_CALL_SQL in the SQL. Failed *_ERROR events can have
  // no status, so a status filter would drop them.
  const FAILED_FILTER = 'failed_calls';

  function filterLabel(field) {
    return field === FAILED_FILTER ? 'Failed calls' : (DIMENSIONS[field] || field);
  }
  function filterValue(field, value) {
    return field === FAILED_FILTER ? 'only' : value;
  }
  const FAILED_CALL_SQL =
      '(event_type IN (\'LLM_ERROR\', \'TOOL_ERROR\') OR ' +
      '(event_type IN (\'LLM_RESPONSE\', \'TOOL_COMPLETED\') AND ' +
      'status = \'ERROR\'))';

  const METRICS = {
    events: {label: 'Total Events', fmt: 'count', sql: 'COUNT(*)'},
    // Empty IDs don't count, as on the page.
    sessions: {
      label: 'Total Sessions', fmt: 'count',
      sql: 'COUNT(DISTINCT NULLIF(session_id, \'\'))',
    },
    users: {
      label: 'Total Users', fmt: 'count', sql: 'COUNT(DISTINCT NULLIF(user_id, \'\'))',
    },
    traces: {
      label: 'Total Traces', fmt: 'count',
      sql: 'COUNT(DISTINCT NULLIF(trace_id, \'\'))',
    },
    // As in the published report (oracle/queries/usage-total-calls.sql), an
    // LLM call is a distinct trace/span pair among LLM_RESPONSE rows, so a
    // streamed response logged as several rows on one span counts once. A
    // row without a span ID counts on its own.
    llm_calls: {
      label: 'LLM Calls',
      fmt: 'count',
      sql: 'COUNT(DISTINCT IF(event_type = \'LLM_RESPONSE\', ' +
          'IF(NULLIF(span_id, \'\') IS NULL, row_key, ' +
          'CONCAT(COALESCE(trace_id, \'\'), \'|\', span_id)), NULL))',
    },
    tool_calls: {
      label: 'Tool Calls',
      fmt: 'count',
      sql: 'COUNTIF(event_type IN (\'TOOL_COMPLETED\', \'TOOL_ERROR\'))',
    },
    // As in the published report (oracle/queries/usage-tool-invocations.sql):
    // distinct invocation IDs among TOOL_COMPLETED rows that name a tool.
    tool_invocations: {
      label: 'Tool Invocations',
      fmt: 'count',
      sql: 'COUNT(DISTINCT IF(event_type = \'TOOL_COMPLETED\' AND ' +
          'NULLIF(tool, \'\') IS NOT NULL, NULLIF(invocation_id, \'\'), NULL))',
    },
    tool_completions: {
      label: 'Tool Completions',
      fmt: 'count',
      sql: 'COUNTIF(event_type = \'TOOL_COMPLETED\')',
    },
    tool_errors: {
      label: 'Tool Errors',
      fmt: 'count',
      better: 'down',
      sql: `COUNTIF(${FAILED_TOOL_SQL})`,
    },
    error_rate: {
      label: 'Error Rate (%)',
      fmt: 'pct',
      better: 'down',
      sql: `100 * SAFE_DIVIDE(COUNTIF(${FAILED_CALL_SQL}), ` +
          'COUNTIF(event_type IN (\'LLM_RESPONSE\', \'LLM_ERROR\', ' +
          '\'TOOL_COMPLETED\', \'TOOL_ERROR\')))',
    },
    avg_llm_latency: {
      label: 'Avg LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'AVG(IF(event_type = \'LLM_RESPONSE\', total_ms, NULL))',
    },
    p50_llm_latency: {
      label: 'P50 LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', total_ms, ' +
          'NULL), 100)[OFFSET(50)]',
    },
    p75_llm_latency: {
      label: 'P75 LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', total_ms, ' +
          'NULL), 100)[OFFSET(75)]',
    },
    p90_llm_latency: {
      label: 'P90 LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', total_ms, ' +
          'NULL), 100)[OFFSET(90)]',
    },
    p95_llm_latency: {
      label: 'P95 LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', total_ms, ' +
          'NULL), 100)[OFFSET(95)]',
    },
    p99_llm_latency: {
      label: 'P99 LLM Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', total_ms, ' +
          'NULL), 100)[OFFSET(99)]',
    },
    avg_ttft: {
      label: 'Avg Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'AVG(IF(event_type = \'LLM_RESPONSE\', ttft_ms, NULL))',
    },
    p50_ttft: {
      label: 'P50 Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', ttft_ms, ' +
          'NULL), 100)[OFFSET(50)]',
    },
    p75_ttft: {
      label: 'P75 Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', ttft_ms, ' +
          'NULL), 100)[OFFSET(75)]',
    },
    p90_ttft: {
      label: 'P90 Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', ttft_ms, ' +
          'NULL), 100)[OFFSET(90)]',
    },
    p95_ttft: {
      label: 'P95 Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', ttft_ms, ' +
          'NULL), 100)[OFFSET(95)]',
    },
    p99_ttft: {
      label: 'P99 Time to First Token (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'LLM_RESPONSE\', ttft_ms, ' +
          'NULL), 100)[OFFSET(99)]',
    },
    avg_tool_latency: {
      label: 'Avg Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'AVG(IF(event_type = \'TOOL_COMPLETED\', total_ms, NULL))',
    },
    p50_tool_latency: {
      label: 'P50 Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'TOOL_COMPLETED\', total_ms, ' +
          'NULL), 100)[OFFSET(50)]',
    },
    p75_tool_latency: {
      label: 'P75 Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'TOOL_COMPLETED\', total_ms, ' +
          'NULL), 100)[OFFSET(75)]',
    },
    p90_tool_latency: {
      label: 'P90 Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'TOOL_COMPLETED\', total_ms, ' +
          'NULL), 100)[OFFSET(90)]',
    },
    p95_tool_latency: {
      label: 'P95 Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'TOOL_COMPLETED\', total_ms, ' +
          'NULL), 100)[OFFSET(95)]',
    },
    p99_tool_latency: {
      label: 'P99 Tool Latency (ms)',
      fmt: 'ms',
      better: 'down',
      sql: 'APPROX_QUANTILES(IF(event_type = \'TOOL_COMPLETED\', total_ms, ' +
          'NULL), 100)[OFFSET(99)]',
    },
    total_tokens: {label: 'Total Tokens', fmt: 'count', sql: 'SUM(total_tokens)'},
    cached_tokens: {
      label: 'Cached Prompt Tokens', fmt: 'count', sql: 'SUM(cached_tokens)',
    },
    thoughts_tokens: {
      label: 'Thinking Tokens', fmt: 'count', sql: 'SUM(thoughts_tokens)',
    },
    cache_hit_rate: {
      label: 'Cache Hit Rate (%)',
      fmt: 'pct',
      better: 'up',
      sql: '100 * SAFE_DIVIDE(SUM(cached_tokens), SUM(prompt_tokens))',
    },
  };

  const KPI_SUBTITLES = {
    events: (s) => `${fmtCount(s.sessions)} sessions, ${fmtCount(s.traces)} traces`,
    sessions: (s) => `${fmtCount(s.users)} users`,
    users: (s) => `${fmtCount(s.sessions)} sessions`,
    traces: (s) => `${fmtCount(s.sessions)} sessions`,
    llm_calls: (s) => `${fmtCount(s.llm_errors)} LLM errors`,
    tool_calls: (s) => `${fmtCount(s.tool_errors)} tool errors`,
    tool_completions: (s) => `of ${fmtCount(s.tool_calls)} tool calls`,
    tool_invocations: (s) => `${fmtCount(s.tool_calls)} tool calls`,
    p50_ttft: (s) => `Average ${fmtMs(s.avg_ttft)}`,
    p75_ttft: (s) => `Average ${fmtMs(s.avg_ttft)}`,
    p90_ttft: (s) => `Average ${fmtMs(s.avg_ttft)}`,
    p95_ttft: (s) => `Average ${fmtMs(s.avg_ttft)}`,
    p99_ttft: (s) => `Average ${fmtMs(s.avg_ttft)}`,
    tool_errors: (s) => `of ${fmtCount(s.tool_calls)} tool calls`,
    error_rate: (s) =>
        `${fmtCount(s.llm_errors + s.tool_errors)} failed LLM and tool calls`,
    avg_llm_latency: (s) => `P95 ${fmtMs(s.p95_llm_latency)}`,
    p50_llm_latency: (s) => `Average ${fmtMs(s.avg_llm_latency)}`,
    p75_llm_latency: (s) => `Average ${fmtMs(s.avg_llm_latency)}`,
    p90_llm_latency: (s) => `Average ${fmtMs(s.avg_llm_latency)}`,
    p95_llm_latency: (s) => `Average ${fmtMs(s.avg_llm_latency)}`,
    p99_llm_latency: (s) => `Average ${fmtMs(s.avg_llm_latency)}`,
    avg_ttft: (s) => `Across ${fmtCount(s.llm_calls)} LLM calls`,
    avg_tool_latency: (s) => `P95 ${fmtMs(s.p95_tool_latency)}`,
    p50_tool_latency: (s) => `Average ${fmtMs(s.avg_tool_latency)}`,
    p75_tool_latency: (s) => `Average ${fmtMs(s.avg_tool_latency)}`,
    p90_tool_latency: (s) => `Average ${fmtMs(s.avg_tool_latency)}`,
    p95_tool_latency: (s) => `Average ${fmtMs(s.avg_tool_latency)}`,
    p99_tool_latency: (s) => `Average ${fmtMs(s.avg_tool_latency)}`,
    total_tokens: (s) => `${fmtCount(s.thoughts_tokens)} thinking tokens`,
    cached_tokens: (s) => `${fmtPct(s.cache_hit_rate)} cache hit rate`,
    thoughts_tokens: (s) => `of ${fmtCount(s.total_tokens)} total tokens`,
    cache_hit_rate: (s) => `${fmtCount(s.cached_tokens)} of ${
        fmtCount(s.prompt_tokens)} prompt tokens`,
  };

  function visual(id, title, type, dim, metric, span, extra) {
    return Object.assign({id, title, type, dim, metric, span}, extra || {});
  }

  // The 8 Looker Studio report pages aligned with spec/chart_manifest.yaml
  // and spec/product_contract.yaml.
  const PAGE_BUILDERS = {
    tokens: (uid, prompt, type) => ({
      id: uid,
      title: 'Token Consumption',
      subtitle: 'Token usage from attributes.usage_metadata over time, by agent, user, and model.',
      prompt,
      kpis: ['total_tokens', 'cache_hit_rate', 'thoughts_tokens', 'llm_calls'],
      visuals: [
        visual(uid + '-1', 'Token Consumption Over Time', 'line',
            'event_date', 'total_tokens', 7, {secondaryMetric: 'cached_tokens'}),
        visual(uid + '-2', 'Token Share by Model', 'donut', 'model',
            'total_tokens', 5),
        visual(uid + '-3', 'Token Usage by Agent', type || 'hbar', 'agent',
            'total_tokens', 6, {limit: 5}),
        visual(uid + '-4', 'Top 5 Users by Token Consumption', 'bar', 'user_id',
            'total_tokens', 6, {limit: 5}),
      ],
    }),
    sessions: (uid, prompt, type) => ({
      id: uid,
      title: 'Agent & Sessions',
      subtitle: 'Sessions, traces, and busiest agents over time.',
      prompt,
      kpis: ['sessions', 'traces', 'users', 'events'],
      visuals: [
        visual(uid + '-1', 'Session Volume Over Time', 'line', 'event_date',
            'sessions', 7, {secondaryMetric: 'traces'}),
        visual(uid + '-2', 'Event Type Mix', 'donut', 'event_type', 'events', 5),
        visual(uid + '-3', 'Top 5 Agents by Sessions', type || 'hbar', 'agent',
            'sessions', 6, {limit: 5}),
        visual(uid + '-4', 'Traces by Agent', 'bar', 'agent', 'traces', 6,
            {limit: 5}),
      ],
    }),
    tools: (uid, prompt, type) => ({
      id: uid,
      title: 'Tool Usage',
      subtitle: 'Tool invocations, completions by agent, and average tool latency.',
      prompt,
      kpis: ['tool_invocations', 'tool_errors', 'p95_tool_latency', 'error_rate'],
      visuals: [
        visual(uid + '-1', 'Tool Calls Over Time', 'line', 'event_date',
            'tool_calls', 7),
        visual(uid + '-2', 'Tool Invocations', type || 'donut', 'tool',
            'tool_invocations', 5),
        visual(uid + '-3', 'Tool Completions by Agent', 'hbar', 'agent',
            'tool_completions', 6),
        visual(uid + '-4', 'Average Tool Latency (ms) by Tool', 'bar', 'tool',
            'avg_tool_latency', 6),
      ],
    }),
    llm: (uid, prompt, type) => ({
      id: uid,
      title: 'LLM Interactions',
      subtitle: 'Model call volume, latency, and time to first token across agents and models.',
      prompt,
      kpis: ['llm_calls', 'avg_llm_latency', 'avg_ttft', 'total_tokens'],
      visuals: [
        visual(uid + '-1', 'LLM Call Volume Over Time', 'line', 'event_date',
            'llm_calls', 7),
        visual(uid + '-2', 'LLM Calls by Model', 'donut', 'model',
            'llm_calls', 5),
        visual(uid + '-3', 'Top 5 Agents by LLM Calls', type || 'hbar', 'agent',
            'llm_calls', 6, {limit: 5}),
        visual(uid + '-4', 'P95 LLM Latency by Model', 'bar', 'model',
            'p95_llm_latency', 6),
      ],
    }),
    users: (uid, prompt, type) => ({
      id: uid,
      title: 'User Analytics',
      subtitle: 'Active users, user growth over time, and top users by sessions and events.',
      prompt,
      kpis: ['users', 'sessions', 'events', 'total_tokens'],
      visuals: [
        visual(uid + '-1', 'User Growth Over Time', 'line', 'event_date',
            'users', 7, {secondaryMetric: 'sessions'}),
        visual(uid + '-2', 'Top 5 Users by Token Consumption', 'donut',
            'user_id', 'total_tokens', 5, {limit: 5}),
        visual(uid + '-3', 'Top 5 Users by Sessions', type || 'hbar', 'user_id',
            'sessions', 6, {limit: 5}),
        visual(uid + '-4', 'Top 5 Users by Events', 'bar', 'user_id',
            'events', 6, {limit: 5}),
      ],
    }),
    latency: (uid, prompt, type, opts) => {
      const p = (opts && opts.percentile) || 95;
      // The percentile chart follows what the prompt asks about: tool
      // latency by tool, time to first token by model, or LLM latency by
      // model.
      const family = (opts && opts.family) || 'llm';
      const focus = {
        llm: {kpi: `p${p}_llm_latency`, title: `P${p} LLM Latency by Model`,
          dim: 'model'},
        tool: {kpi: `p${p}_tool_latency`, title: `P${p} Tool Latency by Tool`,
          dim: 'tool'},
        ttft: {kpi: `p${p}_ttft`, title: `P${p} Time to First Token by Model`,
          dim: 'model'},
      }[family];
      const kpis = [...new Set([focus.kpi, 'avg_ttft', `p${p}_tool_latency`,
        `p${p}_llm_latency`, 'avg_llm_latency'])].slice(0, 4);
      return {
        id: uid,
        title: 'Latency',
        subtitle: 'LLM and tool latency averages, percentiles, and slowest calls.',
        prompt,
        kpis,
        visuals: [
          visual(uid + '-1', 'LLM Latency Over Time', 'line', 'event_date',
              'avg_llm_latency', 7, {secondaryMetric: 'avg_ttft'}),
          visual(uid + '-2', focus.title, type || 'bar', focus.dim, focus.kpi, 5),
          visual(uid + '-3', 'Tool Latency Over Time', 'line', 'event_date',
              'avg_tool_latency', 6),
          visual(uid + '-4', 'Slowest LLM and Tool Calls', 'table', 'span_id',
              'total_ms', 6),
        ],
      };
    },
    errors: (uid, prompt, type) => ({
      id: uid,
      title: 'Errors',
      subtitle: 'Tool errors, failed calls, top agents and tools by errors, and recent messages.',
      prompt,
      kpis: ['error_rate', 'tool_errors', 'llm_calls', 'tool_calls'],
      visuals: [
        visual(uid + '-1', 'Tool Errors Over Time', 'line', 'event_date',
            'tool_errors', 7),
        visual(uid + '-2', 'Top 5 Tools by Errors', type || 'hbar', 'tool',
            'tool_errors', 5, {limit: 5}),
        visual(uid + '-3', 'Top 5 Agents by Tool Errors', 'bar', 'agent',
            'tool_errors', 6, {limit: 5}),
        visual(uid + '-4', 'Recent Errors', 'table', 'span_id', 'total_ms', 6,
            {errorsOnly: true}),
      ],
    }),
    trace_inspector: (uid, prompt, type) => ({
      id: uid,
      title: 'Trace Inspector',
      subtitle: 'Drill into individual events: timestamp, type, agent, user, trace, span, status.',
      prompt,
      kpis: ['events', 'traces', 'sessions', 'error_rate'],
      visuals: [
        visual(uid + '-1', 'Event-Level Trace Inspector', 'table', 'span_id',
            'total_ms', 12, {traceInspector: true}),
        visual(uid + '-2', 'Trace Volume Over Time', 'line', 'event_date',
            'traces', 7),
        visual(uid + '-3', 'Events by Event Type', type || 'donut', 'event_type',
            'events', 5),
      ],
    }),
  };

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------
  const SAMPLE_ROWS = generateSampleEvents();
  const SAMPLE_LABEL = 'agent_events (synthetic sample, 30 days)';

  const state = {
    rows: SAMPLE_ROWS,
    activeView: 'report',
    slicers: {days: 30, agent: 'ALL', model: 'ALL'},
    crossFilters: {},
    copilotMode: 'new',
    activePageId: 'page-tokens',
    pages: [
      PAGE_BUILDERS.tokens('page-tokens', 'Default page', null),
      PAGE_BUILDERS.sessions('page-sessions', 'Default page', null),
    ],
    tableId: 'your-project.your_dataset.agent_events',
  };

  // ---------------------------------------------------------------------------
  // Filtering and aggregation
  // ---------------------------------------------------------------------------
  function newestDate(rows) {
    let max = '';
    for (const r of rows) {
      if (r.event_date > max) max = r.event_date;
    }
    return max;
  }

  // Returns rows in the selected window (or the window just before it when
  // `previousWindow` is true), after controls and cross-filters.
  function filterRows(options) {
    const opts = options || {};
    const newest = newestDate(state.rows);
    if (!newest) return [];
    const days = state.slicers.days;
    const endMs = Date.parse(newest + 'T00:00:00Z') -
        (opts.previousWindow ? days * DAY_MS : 0);
    const startMs = endMs - (days - 1) * DAY_MS;
    if (opts.previousWindow) {
      let oldest = '';
      for (const r of state.rows) {
        if (r.event_date && (!oldest || r.event_date < oldest)) oldest = r.event_date;
      }
      // The previous window counts as covered only when the data reaches
      // back before its first day; data that starts on that day may be cut
      // mid-day (as a row-capped export is).
      if (!oldest || Date.parse(oldest + 'T00:00:00Z') >= startMs) return [];
    }
    return state.rows.filter((r) => {
      const dayMs = Date.parse(r.event_date + 'T00:00:00Z');
      if (Number.isNaN(dayMs) || dayMs < startMs || dayMs > endMs) return false;
      if (state.slicers.agent !== 'ALL' && r.agent !== state.slicers.agent) {
        return false;
      }
      if (state.slicers.model !== 'ALL' && r.model !== state.slicers.model) {
        return false;
      }
      for (const [field, value] of Object.entries(state.crossFilters)) {
        if (field === opts.ignoreField) continue;
        if (field === FAILED_FILTER) {
          if (!isErrorRow(r)) return false;
          continue;
        }
        if (String(r[field] ?? '') !== String(value)) return false;
      }
      return true;
    });
  }

  function mean(values) {
    return values.length ?
        values.reduce((a, b) => a + b, 0) / values.length : null;
  }

  // Nearest-rank percentile; BigQuery's APPROX_QUANTILES can differ slightly.
  function percentile(values, p) {
    if (!values.length) return null;
    const sorted = [...values].sort((a, b) => a - b);
    const rank = Math.ceil((p / 100) * sorted.length);
    return sorted[Math.min(sorted.length - 1, Math.max(0, rank - 1))];
  }

  function isNum(v) {
    return typeof v === 'number' && Number.isFinite(v);
  }

  // A call that failed: an *_ERROR event, or a call logged with an error
  // status.
  function isErrorRow(r) {
    return r.event_type === 'LLM_ERROR' || r.event_type === 'TOOL_ERROR' ||
        ((r.event_type === 'TOOL_COMPLETED' || r.event_type === 'LLM_RESPONSE') &&
         String(r.status).toUpperCase() === 'ERROR');
  }

  function summarize(rows) {
    const sessions = new Set();
    const users = new Set();
    const traces = new Set();
    const llmLatency = [];
    const ttft = [];
    const toolLatency = [];
    // LLM calls are distinct trace/span pairs; a row without a span ID counts
    // on its own. Tool invocations are distinct invocation IDs among
    // TOOL_COMPLETED rows that name a tool. Both match the published report.
    const llmCallKeys = new Set();
    let llmCallsWithoutSpan = 0;
    const toolInvocationIds = new Set();
    let llmResponses = 0;
    let llmErrors = 0;
    let toolCalls = 0;
    let toolCompletions = 0;
    let toolErrors = 0;
    // Token sums stay null when no row has the field, as SUM does in SQL.
    let promptTokens = null;
    let cachedTokens = null;
    let thoughtsTokens = null;
    let totalTokens = null;
    const add = (sum, v) => (isNum(v) ? (sum ?? 0) + v : sum);

    for (const r of rows) {
      if (r.session_id) sessions.add(r.session_id);
      if (r.user_id) users.add(r.user_id);
      if (r.trace_id) traces.add(r.trace_id);
      switch (r.event_type) {
        case 'LLM_RESPONSE':
          llmResponses++;
          if (r.span_id) llmCallKeys.add(`${r.trace_id || ''}|${r.span_id}`);
          else llmCallsWithoutSpan++;
          if (isErrorRow(r)) llmErrors++;
          if (isNum(r.total_ms)) llmLatency.push(r.total_ms);
          if (isNum(r.ttft_ms)) ttft.push(r.ttft_ms);
          break;
        case 'LLM_ERROR':
          llmErrors++;
          break;
        case 'TOOL_COMPLETED':
          toolCalls++;
          toolCompletions++;
          if (r.invocation_id && r.tool) toolInvocationIds.add(r.invocation_id);
          if (isErrorRow(r)) toolErrors++;
          if (isNum(r.total_ms)) toolLatency.push(r.total_ms);
          break;
        case 'TOOL_ERROR':
          toolCalls++;
          toolErrors++;
          break;
        default:
          break;
      }
      promptTokens = add(promptTokens, r.prompt_tokens);
      cachedTokens = add(cachedTokens, r.cached_tokens);
      thoughtsTokens = add(thoughtsTokens, r.thoughts_tokens);
      totalTokens = add(totalTokens, r.total_tokens);
    }

    const llmErrorEvents = rows.filter((r) => r.event_type === 'LLM_ERROR').length;
    // The error rate is over logged call rows, as its SQL is.
    const operations = llmResponses + llmErrorEvents + toolCalls;
    return {
      events: rows.length,
      sessions: sessions.size,
      users: users.size,
      traces: traces.size,
      llm_calls: llmCallKeys.size + llmCallsWithoutSpan,
      llm_errors: llmErrors,
      tool_calls: toolCalls,
      tool_completions: toolCompletions,
      tool_invocations: toolInvocationIds.size,
      tool_errors: toolErrors,
      error_rate: operations ? ((llmErrors + toolErrors) / operations) * 100 : null,
      avg_llm_latency: mean(llmLatency),
      p50_llm_latency: percentile(llmLatency, 50),
      p75_llm_latency: percentile(llmLatency, 75),
      p90_llm_latency: percentile(llmLatency, 90),
      p95_llm_latency: percentile(llmLatency, 95),
      p99_llm_latency: percentile(llmLatency, 99),
      avg_ttft: mean(ttft),
      p50_ttft: percentile(ttft, 50),
      p75_ttft: percentile(ttft, 75),
      p90_ttft: percentile(ttft, 90),
      p95_ttft: percentile(ttft, 95),
      p99_ttft: percentile(ttft, 99),
      avg_tool_latency: mean(toolLatency),
      p50_tool_latency: percentile(toolLatency, 50),
      p75_tool_latency: percentile(toolLatency, 75),
      p90_tool_latency: percentile(toolLatency, 90),
      p95_tool_latency: percentile(toolLatency, 95),
      p99_tool_latency: percentile(toolLatency, 99),
      prompt_tokens: promptTokens,
      cached_tokens: cachedTokens,
      thoughts_tokens: thoughtsTokens,
      total_tokens: totalTokens,
      cache_hit_rate: promptTokens && cachedTokens !== null ?
          (cachedTokens / promptTokens) * 100 : null,
    };
  }

  function compareText(a, b) {
    return a < b ? -1 : a > b ? 1 : 0;
  }

  function aggregateBy(rows, dim, metric, secondaryMetric, keepSecondary) {
    const groups = new Map();
    for (const r of rows) {
      const key = r[dim];
      if (key === '' || key === null || key === undefined) continue;
      const label = String(key);
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(r);
    }
    const series = [];
    for (const [label, list] of groups) {
      const s = summarize(list);
      const value = s[metric];
      const secondary = secondaryMetric ? s[secondaryMetric] : null;
      if (!isNum(value) && !(keepSecondary && isNum(secondary))) continue;
      series.push({label, value: isNum(value) ? value : null, secondary});
    }
    if (dim === 'event_date') {
      series.sort((a, b) => compareText(a.label, b.label));
    } else {
      series.sort((a, b) => (b.value ?? -Infinity) - (a.value ?? -Infinity) ||
          compareText(a.label, b.label));
    }
    return series;
  }

  // ---------------------------------------------------------------------------
  // Formatting and escaping
  // ---------------------------------------------------------------------------
  function fmtCount(n) {
    if (!isNum(n)) return '--';
    const abs = Math.abs(n);
    if (abs >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (abs >= 1e4) return (n / 1e3).toFixed(1) + 'K';
    return Math.round(n).toLocaleString('en-US');
  }

  function fmtMs(n) {
    return isNum(n) ? `${Math.round(n).toLocaleString('en-US')} ms` : '--';
  }

  function fmtPct(n) {
    return isNum(n) ? `${n.toFixed(1)}%` : '--';
  }

  function fmtMetric(metric, value) {
    const kind = METRICS[metric] ? METRICS[metric].fmt : 'count';
    if (kind === 'ms') return fmtMs(value);
    if (kind === 'pct') return fmtPct(value);
    return fmtCount(value);
  }

  function metricLabel(metric) {
    return METRICS[metric] ? METRICS[metric].label : metric;
  }

  function escHtml(s) {
    return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
  }

  function escAttr(s) {
    return escHtml(s).replace(/"/g, '&quot;');
  }

  // A spreadsheet can split a cell at ";" or a tab, so each piece between
  // those separators (and the cell start) is checked on its own.
  const CELL_SEPARATORS = /([;\t])/;

  // Guard rules by export version. Export always writes GUARD_VERSION; import
  // reverses each row with the rules of the version it was written with.
  const GUARD_RULES = {
    v1: {piece: /^'*(?:[ \n\r\f\v]*[=+\-@]|\r)/, start: null},
    v2: {
      piece: /^'*[\s\uFEFF]*[=+\-@\uFF1D\uFF0B\uFF0D\uFF20]/,
      start: /^'*[\r\t]/,
    },
    v3: {
      piece: /^['"]*[\s\uFEFF\u0085]*[=+\-@\uFF1D\uFF0B\uFF0D\uFF20]/,
      start: /^'*[\r\n\t]/,
    },
  };

  function guardText(text, rules = GUARD_RULES[GUARD_VERSION]) {
    const pieces = text.split(CELL_SEPARATORS).map((piece, i) =>
        (i % 2 === 0 && rules.piece.test(piece) ? `'${piece}` : piece))
        .join('');
    return rules.start && rules.start.test(text) ? `'${pieces}` : pieces;
  }

  function unguardPieces(cell, rules) {
    return cell.split(CELL_SEPARATORS).map((piece, i) =>
        (i % 2 === 0 && piece.startsWith('\'') &&
         rules.piece.test(piece.slice(1)) ? piece.slice(1) : piece))
        .join('');
  }

  function unguardText(cell, rules = GUARD_RULES[GUARD_VERSION]) {
    const candidates = [unguardPieces(cell, rules)];
    if (cell.startsWith('\'')) {
      candidates.unshift(unguardPieces(cell.slice(1), rules));
    }
    return candidates.find((c) => guardText(c, rules) === cell) ?? cell;
  }

  function csvCell(v) {
    let s = String(v ?? '');
    if (typeof v === 'string') s = guardText(s);
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  }

  const GUARD_COLUMN = 'copilot_formula_guard';
  const GUARD_VERSION = 'v3';

  const EXPORT_COLUMNS = [
    'timestamp', 'event_date', 'event_type', 'agent', 'model', 'tool',
    'user_id', 'session_id', 'invocation_id', 'trace_id', 'span_id', 'status',
    'error_message', 'is_truncated', 'total_ms', 'ttft_ms', 'prompt_tokens',
    'cached_tokens', 'candidates_tokens', 'thoughts_tokens', 'total_tokens',
  ];

  // Parses RFC 4180 CSV text into an array of string arrays.
  function parseCsv(text) {
    const records = [];
    let record = [];
    let field = '';
    let quoted = false;
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (quoted) {
        if (c === '"' && text[i + 1] === '"') {
          field += '"';
          i++;
        } else if (c === '"') {
          quoted = false;
        } else {
          field += c;
        }
      } else if (c === '"') {
        quoted = true;
      } else if (c === ',') {
        record.push(field);
        field = '';
      } else if (c === '\n' || c === '\r') {
        if (c === '\r' && text[i + 1] === '\n') i++;
        record.push(field);
        records.push(record);
        record = [];
        field = '';
      } else {
        field += c;
      }
    }
    if (field !== '' || record.length) {
      record.push(field);
      records.push(record);
    }
    return records.filter((r) => r.some((cell) => cell.trim() !== ''));
  }

  // ---------------------------------------------------------------------------
  // Prompt compiler (rule-based keyword matching)
  // ---------------------------------------------------------------------------
  function distinctValues(field) {
    const values = new Set();
    for (const r of state.rows) {
      if (r[field]) values.add(String(r[field]));
    }
    return [...values].sort();
  }

  function escapeRegex(s) {
    return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function mentions(text, value) {
    const spaced = value.replace(/[_-]+/g, ' ');
    return new RegExp(`\\b${escapeRegex(value.toLowerCase())}\\b`).test(text) ||
        (spaced !== value &&
         new RegExp(`\\b${escapeRegex(spaced.toLowerCase())}\\b`).test(text));
  }

  const DIMENSION_WORDS = new Set([
    'agent', 'agents', 'model', 'models', 'tool', 'tools', 'user', 'users',
    'status', 'event', 'events', 'type', 'date', 'day', 'days',
  ]);

  function mentionsMember(ql, field, value) {
    const v = value.toLowerCase();
    if (DIMENSION_WORDS.has(v)) {
      const q = escapeRegex(v);
      return new RegExp(`["'\`]${q}["'\`]|\\b${field}\\s*[:=]\\s*${q}\\b`)
          .test(ql);
    }
    return mentions(ql, value);
  }

  function detectFilters(ql) {
    const filters = {};
    let days = null;
    // Grouping clauses ("by agent", "per model") name a dimension, not a
    // member, so they don't count as filters.
    const memberText = ql.replace(
        /\b(by|per|across|for each)\s+(event\s+types?|agents?|models?|tools?|users?|status(?:es)?|days?|dates?|events?)\b/g,
        ' ');
    if (/\b(7d|7 days|last week|past week)\b/.test(ql)) days = 7;
    else if (/\b(14d|14 days|2 weeks|two weeks)\b/.test(ql)) days = 14;
    else if (/\b(30d|30 days|last month|past month)\b/.test(ql)) days = 30;
    else if (/\b(90d|90 days|3 months|three months)\b/.test(ql)) days = 90;
    for (const agent of distinctValues('agent')) {
      if (mentionsMember(memberText, 'agent', agent)) filters.agent = agent;
    }
    for (const model of distinctValues('model')) {
      if (mentionsMember(memberText, 'model', model)) filters.model = model;
    }
    for (const tool of distinctValues('tool')) {
      if (mentionsMember(memberText, 'tool', tool)) filters.tool = tool;
    }
    const user = ql.match(/\buser[-_ ]?(\d{1,6})\b/);
    if (user) {
      // Compare the numbers without leading zeros; an id with no digits
      // ("alice") never matches, even for "user 0".
      const wanted = distinctValues('user_id').find((u) => {
        const digits = u.replace(/[^0-9]/g, '');
        return digits !== '' &&
            digits.replace(/^0+/, '') === user[1].replace(/^0+/, '');
      });
      if (wanted) filters.user_id = wanted;
    }
    if (/\b(only errors|errors only|failed calls only|status error)\b/.test(ql)) {
      filters[FAILED_FILTER] = 'yes';
    }
    return {days, filters};
  }

  function detectChartType(ql) {
    if (/\b(donut|pie)\b/.test(ql)) return 'donut';
    if (/\b(line|trend|over time|time series|area|daily|per day)\b/.test(ql)) {
      return 'line';
    }
    if (/\b(horizontal|hbar|ranked|ranking|top)\b/.test(ql)) return 'hbar';
    if (/\b(table|rows|list)\b/.test(ql)) return 'table';
    if (/\b(bar|column)\b/.test(ql)) return 'bar';
    return null;
  }

  function detectDimension(ql) {
    if (/\bmodels?\b/.test(ql)) return 'model';
    if (/\btools?\b/.test(ql)) return 'tool';
    if (/\bagents?\b/.test(ql)) return 'agent';
    if (/\busers?\b/.test(ql)) return 'user_id';
    if (/\bevent types?\b/.test(ql)) return 'event_type';
    if (/\bstatus\b/.test(ql)) return 'status';
    if (/\b(daily|trend|over time|per day|date)\b/.test(ql)) return 'event_date';
    // A bare "day" or "days" ("events by day over time") means the date, but
    // not a time window such as "last 7 days" when there is no "by".
    if (/\b(?:days?|dates)\b/.test(ql) &&
        !/\b(?:last|past|\d+)\s+days?\b/.test(ql)) {
      return 'event_date';
    }
    return 'agent';
  }

  // A percentile right next to time-to-first-token wording, in either order;
  // the percentile is captured (group 1 or 2) so "p50 LLM latency and p99
  // ttft" pairs 99 with ttft rather than the first percentile in the prompt.
  const TTFT_PERCENTILE_RE = new RegExp(
      '\\bp(50|75|90|95|99)\\s+(?:ttft|time to first token|first token)\\b|' +
      '\\b(?:ttft|time to first token|first token)\\s+p(50|75|90|95|99)\\b');

  function detectMetric(ql) {
    const tool = /\btools?\b/.test(ql);
    // Time to first token wins over generic "latency" wording when the
    // percentile sits right next to it, in either order ("p99 ttft", "ttft p99",
    // "p99 ttft latency"), unless tool latency is meant. "p95 LLM latency and
    // time to first token" stays LLM latency.
    const ttftPct = ql.match(TTFT_PERCENTILE_RE);
    if (ttftPct && !/\btool latency\b/.test(ql)) {
      return `p${ttftPct[1] || ttftPct[2]}_ttft`;
    }
    if (/\bp50\b/.test(ql) && /\blatency\b/.test(ql)) {
      return tool ? 'p50_tool_latency' : 'p50_llm_latency';
    }
    if (/\bp75\b/.test(ql) && /\blatency\b/.test(ql)) {
      return tool ? 'p75_tool_latency' : 'p75_llm_latency';
    }
    if (/\bp90\b/.test(ql) && /\blatency\b/.test(ql)) {
      return tool ? 'p90_tool_latency' : 'p90_llm_latency';
    }
    if (/\bp95\b/.test(ql) && /\blatency\b/.test(ql)) {
      return tool ? 'p95_tool_latency' : 'p95_llm_latency';
    }
    if (/\bp99\b/.test(ql) && /\blatency\b/.test(ql)) {
      return tool ? 'p99_tool_latency' : 'p99_llm_latency';
    }
    if (/\b(ttft|first token)\b/.test(ql)) return 'avg_ttft';
    if (/\b(latency|duration|slow\w*)\b/.test(ql)) {
      return tool ? 'avg_tool_latency' : 'avg_llm_latency';
    }
    if (/\bcache\b/.test(ql)) return 'cache_hit_rate';
    if (/\b(thinking|thoughts?)\b/.test(ql)) return 'thoughts_tokens';
    if (/\btokens?\b/.test(ql)) return 'total_tokens';
    if (/\b(error rate|failure rate)\b/.test(ql)) return 'error_rate';
    if (/\b(errors?|fail\w*)\b/.test(ql)) return 'tool_errors';
    if (/\bsessions?\b/.test(ql)) return 'sessions';
    if (/\btraces?\b/.test(ql)) return 'traces';
    if (/\bllm calls?\b/.test(ql)) return 'llm_calls';
    if (/\btool completions?\b/.test(ql)) return 'tool_completions';
    if (/\btool invocations?\b/.test(ql)) return 'tool_invocations';
    if (/\btool calls?\b/.test(ql)) return 'tool_calls';
    if (/\busers?\b/.test(ql)) return 'users';
    return 'events';
  }

  // The latency percentile a prompt asks for ("p99 latency"), or 95. For a
  // first-token prompt it is the percentile next to the first-token wording.
  function detectPercentile(ql) {
    const t = detectLatencyFamily(ql) === 'ttft' ? ql.match(TTFT_PERCENTILE_RE) : null;
    if (t) return Number(t[1] || t[2]);
    const m = ql.match(/\bp(50|75|90|95|99)\b/);
    return m ? Number(m[1]) : 95;
  }

  // Which latency a percentile prompt is about: tool latency ("p99 tool
  // latency"), time to first token ("p95 ttft", "p90 time to first token"),
  // or LLM latency.
  function detectLatencyFamily(ql) {
    if (/\bp\d\d\s+(?:tool\b|tool latency)|\btool latency\b|\blatency (?:of|for|by) tools?\b/
            .test(ql)) {
      return 'tool';
    }
    // Time to first token with the percentile next to it, in either order:
    // "p95 ttft" or "ttft p99 by model".
    if (TTFT_PERCENTILE_RE.test(ql)) return 'ttft';
    return 'llm';
  }

  // The grouping dimension is the words right after the last "by", up to a
  // restriction such as "for model m1" or "in the last 7 days".
  function dimensionText(ql) {
    const byAt = ql.lastIndexOf(' by ');
    if (byAt < 0) return ql;
    const rest = ql.slice(byAt + 4);
    const stop = rest.search(
        /\b(for|where|in|with|during|over|from|on|only|excluding|last|past)\b/);
    return stop > 0 ? rest.slice(0, stop) : rest;
  }

  function detectTheme(ql) {
    if (/\b(trace inspector|inspector|drill[- ]?through|event log|raw events)\b/
            .test(ql)) {
      return 'trace_inspector';
    }
    if (/\b(errors?|fail\w*|exceptions?|truncat\w*)\b/.test(ql)) return 'errors';
    if (/\b(latency|ttft|first token|slow\w*|p50|p75|p90|p95|p99|percentile|duration|performance)\b/
            .test(ql)) {
      return 'latency';
    }
    if (/\b(tokens?|cache|cached|caching|thinking)\b/.test(ql)) return 'tokens';
    if (/\b(tools?|function calls?|invocations?|completions?)\b/.test(ql)) {
      return 'tools';
    }
    if (/\b(llm interactions?|model calls?|model usage|llm call volume|llm call trends)\b/
            .test(ql)) {
      return 'llm';
    }
    if (/\b(user analytics|user growth|top users?)\b/.test(ql)) return 'users';
    if (/\b(overview|activity|adoption|traces?|summary|agent\s*(?:&|and)\s*sessions?)\b/
            .test(ql) ||
        (/\bsessions?\b/.test(ql) && !/\bby\b/.test(ql))) {
      return 'sessions';
    }
    return null;
  }

  let idCounter = 0;
  function newId(prefix) {
    idCounter += 1;
    return `${prefix}-${Date.now().toString(36)}-${idCounter.toString(36)}`;
  }

  function compilePrompt(rawPrompt) {
    const prompt = rawPrompt.trim();
    const ql = prompt.toLowerCase();
    const steps = [];
    const {days, filters} = detectFilters(ql);
    const chartType = detectChartType(ql);
    if (days) steps.push(`Date range: last ${days} days`);
    if (Object.keys(filters).length) {
      steps.push('Filters: ' +
          Object.entries(filters).map(([k, v]) => `${k} = ${v}`).join(', '));
    }

    const filterOnly = /^(filter|show only|restrict|focus on)\b/.test(ql) &&
        !/(dashboard|report|chart|plot|create|build|add|compare|breakdown|analy[sz]e)/
             .test(ql);
    if (filterOnly && (days || Object.keys(filters).length)) {
      return {
        action: 'filter', days, filters, steps,
        reply: 'Applied the filters to the current page.',
      };
    }

    const wantsNewPage = /\b(new|another)\s+(page|dashboard|tab)\b/.test(ql);
    // "Make" switches charts only when it names what is already on the page
    // ("make it a pie", "make the charts tables"); "make a bar chart of tool
    // usage" asks for a new chart.
    const switchWords = /\b(switch|change|convert)\b|\bmake\s+(?:it|them|this|these|all|the\s+charts?|charts?|visuals?)\b/;
    if (!wantsNewPage && switchWords.test(ql) && chartType) {
      steps.push(`Chart type: ${chartType}`);
      return {
        action: 'switch_chart', chartType, days, filters, steps,
        reply: `Switched the charts on this page to <b>${chartType}</b>.`,
      };
    }

    const byAt = ql.lastIndexOf(' by ');
    const metricText = byAt >= 0 ? ql.slice(0, byAt) : ql;
    const dim = detectDimension(dimensionText(ql));
    const metric = detectMetric(metricText);

    if (!wantsNewPage &&
        (/^(add|pin|include|append)\b/.test(ql) ||
         state.copilotMode === 'modify')) {
      const type = chartType || (dim === 'event_date' ? 'line' : 'hbar');
      const added = visual(newId('v'),
          `${metricLabel(metric)} by ${DIMENSIONS[dim]}`, type, dim, metric, 6,
          {isNew: true});
      steps.push(`New ${type} chart: ${metric} by ${dim}`);
      return {
        action: 'add_visual', visual: added, days, filters, steps,
        reply: `Added <b>${escHtml(added.title)}</b> to this page.`,
      };
    }

    const uid = newId('page');
    const theme = detectTheme(ql);
    // Every page already has its own per-day chart, so a time cue such as
    // "over time" or "daily" doesn't turn the per-agent or per-model charts
    // into lines; only asking for a line or area chart does.
    const categoricalType = chartType === 'line' && !/\b(line|area)\b/.test(ql) ?
        null : chartType;
    let page;
    if (theme) {
      page = PAGE_BUILDERS[theme](uid, prompt, categoricalType,
          {percentile: detectPercentile(ql), family: detectLatencyFamily(ql)});
      steps.push(`Matched the ${theme} Looker Studio page`);
    } else {
      const type = dim === 'event_date' ? (chartType || 'line') :
                                          (categoricalType || 'bar');
      const altDim = dim === 'agent' ? 'model' : 'agent';
      const kpis = [...new Set([
        KPI_SUBTITLES[metric] ? metric : 'events', 'sessions', 'llm_calls',
        'error_rate',
      ])].slice(0, 4);
      page = {
        id: uid,
        title: `${metricLabel(metric)} by ${DIMENSIONS[dim]}`,
        subtitle: 'Built from your prompt.',
        prompt,
        kpis,
        visuals: [
          visual(uid + '-1', `${metricLabel(metric)} by ${DIMENSIONS[dim]}`,
              type, dim, metric, 6),
          visual(uid + '-2', `${metricLabel(metric)} Over Time`, 'line',
              'event_date', metric, 6),
          visual(uid + '-3', `${metricLabel(metric)} by ${DIMENSIONS[altDim]}`,
              'donut', altDim, metric, 5),
          visual(uid + '-4', 'Slowest LLM and Tool Calls', 'table', 'span_id',
              'total_ms', 7),
        ],
      };
      steps.push(`No template matched; built a custom page for ${metric} by ${dim}`);
    }
    steps.push(`${page.kpis.length} scorecards and ${page.visuals.length} charts`);
    return {
      action: 'create_page', page, days, filters, steps,
      reply: `Created the page <b>${escHtml(page.title)}</b>.`,
    };
  }

  // ---------------------------------------------------------------------------
  // BigQuery SQL
  // ---------------------------------------------------------------------------
  const PROJECT_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;
  const DATASET_RE = /^[A-Za-z_][A-Za-z0-9_]{0,1023}$/;
  const TABLE_RE = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,1023}$/;

  function parseTableId(text) {
    const parts = String(text).trim().split('.');
    if (parts.length !== 3) return null;
    const [project, dataset, table] = parts;
    if (!PROJECT_RE.test(project) || !DATASET_RE.test(dataset) ||
        !TABLE_RE.test(table)) {
      return null;
    }
    return parts;
  }

  function sqlString(value) {
    const escaped = String(value)
                        .replace(/\\/g, '\\\\')
                        .replace(/'/g, '\\\'')
                        .replace(/\r/g, '\\r')
                        .replace(/\n/g, '\\n');
    return `'${escaped}'`;
  }

  function sqlComment(text) {
    return String(text).replace(/[\r\n]+/g, ' ');
  }

  function sqlFilters(ignoreField) {
    const clauses = [];
    if (state.slicers.agent !== 'ALL') {
      clauses.push(`agent = ${sqlString(state.slicers.agent)}`);
    }
    if (state.slicers.model !== 'ALL') {
      clauses.push(`model = ${sqlString(state.slicers.model)}`);
    }
    for (const [field, value] of Object.entries(state.crossFilters)) {
      if (field === ignoreField) continue;
      if (field === FAILED_FILTER) clauses.push(FAILED_CALL_SQL);
      else if (DIMENSIONS[field]) clauses.push(`${field} = ${sqlString(value)}`);
    }
    return clauses;
  }

  function whereSql(extra, ignoreField) {
    const clauses = [...sqlFilters(ignoreField), ...(extra || [])];
    return clauses.length ? `\nWHERE\n  ${clauses.join('\n  AND ')}` : '';
  }

  const DONUT_SLICES = 6;
  const ROW_LIST_LIMIT = 12;
  const VISUAL_LIMITS = {
    bar: 8, hbar: 7, donut: DONUT_SLICES, table: ROW_LIST_LIMIT,
  };
  const LINE_CATEGORY_LIMIT = 10;

  function visualLimit(v) {
    if (v.type === 'line') {
      return v.dim === 'event_date' ? null : (v.limit || LINE_CATEGORY_LIMIT);
    }
    return v.limit || VISUAL_LIMITS[v.type] || null;
  }

  function isRowList(v) {
    return v.dim === 'span_id';
  }

  function generatePageSql(page, tableParts) {
    const table = tableParts.join('.');
    const days = state.slicers.days;
    const inWindow = `event_date > DATE_SUB(window_end, INTERVAL ${days} DAY)`;
    const lines = [
      `-- Looker Studio Copilot preview: ${sqlComment(page.title)}`,
      `-- Prompt: ${sqlComment(page.prompt)}`,
      '-- Run as one multi-statement query. Days are UTC, as on the page. The',
      '-- window ends on',
      `-- the newest day with data and covers ${days} days; scorecards also return`,
      '-- the window before it for the deltas.',
      '',
      '-- BigQuery needs every DECLARE at the start of the script.',
      '-- Payload columns can be missing from the table, so the temp table is',
      '-- built with EXECUTE IMMEDIATE and reads only the ones that exist.',
      'DECLARE present ARRAY<STRING> DEFAULT (',
      `  SELECT ARRAY_AGG(column_name) FROM \`${tableParts[0]}.${
          tableParts[1]}\`.INFORMATION_SCHEMA.COLUMNS`,
      `  WHERE table_name = ${sqlString(tableParts[2])});`,
      '',
      '-- Look for the newest day in recent partitions first, and fall back',
      '-- to the whole table when it has no recent data.',
      'DECLARE window_end DATE DEFAULT (',
      `  SELECT MAX(DATE(timestamp, 'UTC')) FROM \`${table}\``,
      `  WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL ${
          2 * days} DAY));`,
      'IF window_end IS NULL THEN',
      '  SET window_end = (',
      `    SELECT MAX(DATE(timestamp, 'UTC')) FROM \`${table}\``,
      '    WHERE timestamp >= TIMESTAMP \'0001-01-01\');',
      'END IF;',
      '',
      'EXECUTE IMMEDIATE REPLACE(REPLACE(REPLACE("""',
      'CREATE TEMP TABLE events AS',
      'SELECT',
      '  DATE(timestamp, \'UTC\') AS event_date,',
      '  timestamp,',
      '  -- A missing event type is UNKNOWN, as on the page.',
      '  COALESCE(NULLIF(event_type, \'\'), \'UNKNOWN\') AS event_type,',
      '  agent,',
      '  user_id,',
      '  session_id,',
      '  invocation_id,',
      '  trace_id,',
      '  span_id,',
      '  -- Counts a row without a span ID as its own LLM call, as on the page.',
      '  GENERATE_UUID() AS row_key,',
      '  -- A missing status counts as OK, as on the page.',
      '  COALESCE(NULLIF(UPPER(status), \'\'), \'OK\') AS status,',
      '  error_message,',
      '  COALESCE(NULLIF(JSON_VALUE(@@ATTRIBUTES@@, \'$.model\'), \'\'),',
      '           JSON_VALUE(@@ATTRIBUTES@@, \'$.model_version\')) AS model,',
      '  COALESCE(NULLIF(JSON_VALUE(@@CONTENT@@, \'$.tool\'), \'\'),',
      '           JSON_VALUE(@@CONTENT@@, \'$.tool_name\')) AS tool,',
      '  SAFE_CAST(JSON_VALUE(@@LATENCY_MS@@, \'$.total_ms\') AS FLOAT64)',
      '    AS total_ms,',
      '  SAFE_CAST(JSON_VALUE(@@LATENCY_MS@@, \'$.time_to_first_token_ms\')',
      '    AS FLOAT64) AS ttft_ms,',
      '  COALESCE(',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.prompt_token_count\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.prompt_tokens\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@CONTENT@@, \'$.usage.prompt\') AS INT64))',
      '    AS prompt_tokens,',
      '  COALESCE(',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.cached_content_token_count\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.cached_tokens\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@CONTENT@@, \'$.usage.cached_tokens\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@CONTENT@@,',
      '      \'$.usage.prompt_tokens_details.cached_tokens\') AS INT64))',
      '    AS cached_tokens,',
      '  SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '    \'$.usage_metadata.thoughts_token_count\') AS INT64) AS thoughts_tokens,',
      '  COALESCE(',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.total_token_count\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@ATTRIBUTES@@,',
      '      \'$.usage_metadata.total_tokens\') AS INT64),',
      '    SAFE_CAST(JSON_VALUE(@@CONTENT@@, \'$.usage.total\') AS INT64))',
      '    AS total_tokens',
      `FROM \`${table}\``,
      `WHERE timestamp >= TIMESTAMP(DATE_SUB(@window_end, INTERVAL ${
          2 * days - 1} DAY), 'UTC')`,
      '  AND timestamp < TIMESTAMP(DATE_ADD(@window_end, INTERVAL 1 DAY), \'UTC\')',
      '""",',
      '  \'@@ATTRIBUTES@@\', IF(\'attributes\' IN UNNEST(present), \'attributes\',',
      '    \'CAST(NULL AS STRING)\')),',
      '  \'@@CONTENT@@\', IF(\'content\' IN UNNEST(present), \'content\',',
      '    \'CAST(NULL AS STRING)\')),',
      '  \'@@LATENCY_MS@@\', IF(\'latency_ms\' IN UNNEST(present), \'latency_ms\',',
      '    \'CAST(NULL AS STRING)\'))',
      'USING window_end AS window_end;',
      '',
      '-- Scorecards for the window and the one before it',
      'SELECT',
      `  IF(${inWindow}, 'current', 'previous') AS period,`,
      page.kpis.map((k) => `  ${METRICS[k].sql} AS ${k}`).join(',\n'),
      `FROM events${whereSql()}`,
      'GROUP BY period',
      'ORDER BY period;',
      '',
      '-- Whether any row is older than the previous window, the same rule the',
      '-- page uses before it shows deltas; treat the previous row above as',
      '-- partial when this is false. It reads only the timestamp column.',
      `SELECT EXISTS(SELECT 1 FROM \`${table}\``,
      `  WHERE timestamp < TIMESTAMP(DATE_SUB(window_end, INTERVAL ${
          2 * days - 1} DAY), 'UTC'))`,
      '  AS previous_window_covered;',
    ];

    for (const v of page.visuals) {
      lines.push('', `-- ${sqlComment(v.title)}`);
      if (isRowList(v)) {
        if (v.traceInspector) {
          lines.push(
              'SELECT timestamp, event_type, agent, user_id, trace_id,',
              '  span_id, status, total_ms, error_message',
              `FROM events${whereSql([inWindow])}`,
              'ORDER BY timestamp DESC',
              `LIMIT ${ROW_LIST_LIMIT};`);
          continue;
        }
        const filter = v.errorsOnly ?
            '(event_type IN (\'LLM_ERROR\', \'TOOL_ERROR\') OR ' +
                '(event_type IN (\'LLM_RESPONSE\', \'TOOL_COMPLETED\') ' +
                'AND status = \'ERROR\'))' :
            'event_type IN (\'LLM_RESPONSE\', \'LLM_ERROR\', ' +
                '\'TOOL_COMPLETED\', \'TOOL_ERROR\')';
        const extraRows = v.errorsOnly ? [inWindow, filter] :
                                         [inWindow, filter, 'total_ms IS NOT NULL'];
        lines.push(
            'SELECT timestamp, event_type, agent, model, tool, total_ms,',
            '  total_tokens, status, error_message',
            `FROM events${whereSql(extraRows)}`,
            `ORDER BY ${v.errorsOnly ? 'timestamp' : 'total_ms'} DESC`,
            `LIMIT ${ROW_LIST_LIMIT};`);
        continue;
      }
      const select = [`  ${v.dim}`, `  ${METRICS[v.metric].sql} AS ${v.metric}`];
      if (v.secondaryMetric) {
        select.push(`  ${METRICS[v.secondaryMetric].sql} AS ${v.secondaryMetric}`);
      }
      const extra = v.dim === 'event_date' ? [inWindow] :
                                             [inWindow, `NULLIF(${v.dim}, '') IS NOT NULL`];
      const from = `FROM events${whereSql(extra, v.dim)}`;
      const having = v.type === 'line' && v.secondaryMetric ?
          `HAVING ${v.metric} IS NOT NULL OR ${v.secondaryMetric} IS NOT NULL` :
          v.type === 'donut' ? `HAVING ${v.metric} > 0` :
                               `HAVING ${v.metric} IS NOT NULL`;
      const limit = visualLimit(v);
      if (v.dim === 'event_date') {
        if (limit) {
          lines.push('SELECT * FROM (', 'SELECT', select.join(',\n'), from,
              'GROUP BY event_date', having,
              `ORDER BY event_date DESC\nLIMIT ${limit}`, ')',
              'ORDER BY event_date;');
        } else {
          lines.push('SELECT', select.join(',\n'), from, 'GROUP BY event_date',
              having, 'ORDER BY event_date;');
        }
      } else if (v.type === 'donut' && foldsOther(v) &&
                 isDistinctCountMetric(v.metric)) {
        // Groups of a distinct count can share members, so the folded label
        // is joined back to the rows and the metric counted again over it.
        const slices = limit || DONUT_SLICES;
        lines.push(
            'WITH grouped AS (',
            `  SELECT ${v.dim}, ${METRICS[v.metric].sql} AS value`,
            `  ${from.replace(/\n/g, '\n  ')}`,
            `  GROUP BY ${v.dim}`,
            '), ranked AS (',
            '  SELECT *,',
            `    ROW_NUMBER() OVER (ORDER BY value DESC, ${v.dim}) AS rn,`,
            '    COUNT(*) OVER () AS n_groups',
            '  FROM grouped',
            '  WHERE value > 0',
            '), labeled AS (',
            `  SELECT ${v.dim}, rn,`,
            `    IF(n_groups <= ${slices} OR rn < ${slices}, ${v.dim},`,
            `       CONCAT('Other (', CAST(n_groups - ${
                slices - 1} AS STRING), ')')) AS label`,
            '  FROM ranked',
            ')',
            'SELECT',
            `  label AS ${v.dim},`,
            `  ${METRICS[v.metric].sql} AS ${v.metric}`,
            `FROM events JOIN labeled USING (${v.dim})${whereSql(extra, v.dim)}`,
            'GROUP BY label',
            'ORDER BY MIN(rn);');
      } else if (v.type === 'donut' && foldsOther(v)) {
        const slices = limit || DONUT_SLICES;
        lines.push(
            'WITH grouped AS (',
            `  SELECT ${v.dim}, ${METRICS[v.metric].sql} AS value`,
            `  ${from.replace(/\n/g, '\n  ')}`,
            `  GROUP BY ${v.dim}`,
            '), ranked AS (',
            '  SELECT *,',
            `    ROW_NUMBER() OVER (ORDER BY value DESC, ${v.dim}) AS rn,`,
            '    COUNT(*) OVER () AS n_groups',
            '  FROM grouped',
            '  WHERE value > 0',
            ')',
            'SELECT',
            `  IF(n_groups <= ${slices} OR rn < ${slices}, ${v.dim},`,
            `     CONCAT('Other (', CAST(n_groups - ${
                slices - 1} AS STRING), ')')) AS ${v.dim},`,
            `  SUM(value) AS ${v.metric}`,
            'FROM ranked',
            'GROUP BY 1',
            'ORDER BY MIN(rn);');
      } else {
        lines.push('SELECT', select.join(',\n'), from, `GROUP BY ${v.dim}`,
            having, `ORDER BY ${v.metric} DESC, ${v.dim}` +
                (limit ? `\nLIMIT ${limit};` : ';'));
      }
    }
    return lines.join('\n');
  }

  // ---------------------------------------------------------------------------
  // Charts
  // ---------------------------------------------------------------------------
  const tooltipEl = document.getElementById('chartTooltip');

  function showTooltip(e, html) {
    tooltipEl.innerHTML = html;
    tooltipEl.classList.remove('hidden');
    const pad = 12;
    let x = e.clientX + pad;
    let y = e.clientY + pad;
    const rect = tooltipEl.getBoundingClientRect();
    if (x + rect.width > window.innerWidth - 8) x = e.clientX - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = e.clientY - rect.height - pad;
    tooltipEl.style.left = x + 'px';
    tooltipEl.style.top = y + 'px';
  }

  function hideTooltip() {
    tooltipEl.classList.add('hidden');
  }

  function tooltipHtml(d, metric, secondaryMetric, hint) {
    let html = `<div style="font-weight:600;">${escHtml(d.label)}</div>` +
        `<div>${escHtml(metricLabel(metric))}: <b>${
            escHtml(fmtMetric(metric, d.value))}</b></div>`;
    if (secondaryMetric) {
      html += `<div>${escHtml(metricLabel(secondaryMetric))}: <b>${
          escHtml(fmtMetric(secondaryMetric, d.secondary))}</b></div>`;
    }
    if (hint) {
      html += '<div style="color:var(--muted-foreground);margin-top:2px;">' +
          'Click to cross-filter</div>';
    }
    return html;
  }

  function toggleCrossFilter(field, value) {
    if (field === 'event_date' || !DIMENSIONS[field]) return;
    const focusKey = focusKeyOf(document.activeElement);
    if (state.crossFilters[field] === value) {
      delete state.crossFilters[field];
    } else {
      state.crossFilters[field] = value;
    }
    renderAll();
    restoreFocus(focusKey);
  }

  // Cross-filtering redraws every chart, which would drop keyboard focus. Note
  // which member had focus (its chart or the Focus dialog, and its label) and
  // focus the matching member again after the redraw.
  function focusKeyOf(el) {
    if (!el || typeof el.getAttribute !== 'function' || typeof el.closest !== 'function') {
      return null;
    }
    const label = el.getAttribute('aria-label');
    if (!label || !label.startsWith('Filter by ')) return null;
    if (el.closest('#focusModal')) return {scope: 'focusModal', label};
    const card = el.closest('.vis-card');
    const focusBtn = card && card.querySelector('[data-focus]');
    return focusBtn ? {scope: focusBtn.dataset.focus, label} : null;
  }

  function restoreFocus(key) {
    if (!key || typeof document.querySelectorAll !== 'function') return;
    let root = null;
    if (key.scope === 'focusModal') {
      root = document.getElementById('focusModal');
    } else {
      const btn = Array.from(document.querySelectorAll('[data-focus]') || [])
          .find((b) => b.dataset && b.dataset.focus === key.scope);
      root = btn && typeof btn.closest === 'function' ? btn.closest('.vis-card') : null;
    }
    if (!root || typeof root.querySelectorAll !== 'function') return;
    const target = Array.from(root.querySelectorAll('[aria-label]') || []).find((n) =>
        typeof n.getAttribute === 'function' &&
        n.getAttribute('aria-label') === key.label &&
        n.getAttribute('tabindex') !== '-1');
    if (target && typeof target.focus === 'function') {
      target.focus();
    } else if (key.scope === 'focusModal') {
      // The member left the redrawn chart; keep focus inside the open dialog.
      const close = document.getElementById('btnCloseFocus');
      if (close && typeof close.focus === 'function') close.focus();
    }
  }

  function emptyStateHtml() {
    return '<div style="height:175px;display:flex;align-items:center;' +
        'justify-content:center;font-size:12px;color:var(--muted-foreground);">' +
        'No matching rows for the current filters.</div>';
  }

  function axisLabel(label, dim) {
    if (dim === 'event_date') return label.slice(5);
    return label.length > 10 ? label.slice(0, 9) + '…' : label;
  }

  function renderLineChart(container, series, vis) {
    if (!series.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    const W = 540, H = 210, padL = 56, padR = 16, padT = 18, padB = 34;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const hasSec = Boolean(vis.secondaryMetric);
    const isPctAxis = METRICS[vis.metric] && METRICS[vis.metric].fmt === 'pct' &&
        (!hasSec ||
         (METRICS[vis.secondaryMetric] &&
          METRICS[vis.secondaryMetric].fmt === 'pct'));
    let maxVal = Math.max(1, ...series.map((d) => Math.max(
        isNum(d.value) ? d.value : 0,
        hasSec && isNum(d.secondary) ? d.secondary : 0))) * 1.1;
    if (isPctAxis) maxVal = Math.min(maxVal, 100);
    // Per-day points sit at their date, so days without data leave a gap
    // instead of being squeezed out; other lines space members evenly.
    const dayMs = vis.dim === 'event_date' ?
        series.map((d) => Date.parse(`${d.label}T00:00:00Z`)) : null;
    const byDate = dayMs && dayMs.every((ms) => !Number.isNaN(ms)) &&
        dayMs[dayMs.length - 1] > dayMs[0];
    const xFor = (i) => padL + (series.length === 1 ? plotW / 2 :
        byDate ? ((dayMs[i] - dayMs[0]) / (dayMs[dayMs.length - 1] - dayMs[0])) * plotW :
                 (i / (series.length - 1)) * plotW);
    const yFor = (v) =>
        padT + plotH - (Math.min(Math.max(v, 0), maxVal) / maxVal) * plotH;
    const runs = (pick) => {
      const out = [];
      let cur = [];
      series.forEach((d, i) => {
        if (isNum(pick(d))) {
          cur.push([xFor(i).toFixed(1), yFor(pick(d)).toFixed(1)]);
        } else if (cur.length) {
          out.push(cur);
          cur = [];
        }
      });
      if (cur.length) out.push(cur);
      return out;
    };
    const ptsOf = (run) => run.map(([x, y]) => `${x},${y}`).join(' ');
    const gid = gradientId();
    const lineOf = (run, color, attrs) => (run.length === 1 ?
        `<circle cx="${run[0][0]}" cy="${run[0][1]}" r="2.5" fill="${color}"/>` :
        `<polyline fill="none" stroke="${color}" stroke-linejoin="round" ${
            attrs} points="${ptsOf(run)}"/>`);
    const runs1 = runs((d) => d.value);
    const area = runs1.filter((run) => run.length > 1)
        .map((run) => `<polygon points="${run[0][0]},${padT + plotH} ${
            ptsOf(run)} ${run[run.length - 1][0]},${padT + plotH}" ` +
            `fill="url(#${gid})"/>`)
        .join('');
    const line1 = runs1.map((run) => lineOf(run, 'var(--chart-1)',
        'stroke-width="2.2"')).join('');
    const line2 = hasSec ? runs((d) => d.secondary).map((run) => lineOf(run,
        'var(--chart-2)', 'stroke-width="2" stroke-dasharray="5,3"')).join('') :
                           '';

    let grid = '';
    for (let g = 0; g <= 4; g++) {
      const y = padT + (g / 4) * plotH;
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" ` +
          'stroke="var(--border)" stroke-dasharray="3,3"/>' +
          `<text x="${padL - 6}" y="${y + 4}" text-anchor="end" ` +
          `fill="var(--muted-foreground)" font-size="10">${
              escHtml(fmtMetric(vis.metric, maxVal * (1 - g / 4)))}</text>`;
    }

    const step = Math.max(1, Math.ceil(series.length / 6));
    let xLabels = '';
    series.forEach((d, i) => {
      if (i % step === 0 || i === series.length - 1) {
        xLabels += `<text x="${xFor(i)}" y="${H - 10}" text-anchor="middle" ` +
            `fill="var(--muted-foreground)" font-size="10">${
                escHtml(axisLabel(d.label, vis.dim))}</text>`;
      }
    });
    const dots = series
        .map((d, i) => (!isNum(d.value) ? '' : `<circle cx="${xFor(i).toFixed(1)}" cy="${
            yFor(d.value).toFixed(1)}" r="3.5" fill="var(--chart-1)" ` +
            `stroke="var(--card)" stroke-width="1.5"${
                vis.dim === 'event_date' ? '' : ' style="cursor:pointer"'}${
                memberKeyAttrs(vis, d.label)} ` +
            `data-idx="${i}"/>`))
        .join('');

    const swatch = (color, metric) => '<span style="display:flex;' +
        'align-items:center;gap:6px;"><span class="legend-swatch" ' +
        `style="background:${color}"></span>${escHtml(metricLabel(metric))}</span>`;
    container.innerHTML = `<div class="line-legend">${
        swatch('var(--chart-1)', vis.metric)}${
        hasSec ? swatch('var(--chart-2)', vis.secondaryMetric) : ''}</div>` +
        `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:208px;` +
        'overflow:visible;" role="img">' +
        `<defs><linearGradient id="${gid}" x1="0" y1="0" ` +
        'x2="0" y2="1"><stop offset="0%" stop-color="var(--chart-1)" ' +
        'stop-opacity="0.28"/><stop offset="100%" stop-color="var(--chart-1)" ' +
        'stop-opacity="0.02"/></linearGradient></defs>' + grid +
        area + line1 + line2 + dots + xLabels + '</svg>';

    container.querySelectorAll('circle[data-idx]').forEach((el) => {
      const d = series[Number(el.dataset.idx)];
      el.addEventListener('mousemove', (e) => showTooltip(e, tooltipHtml(
          d, vis.metric, vis.secondaryMetric, vis.dim !== 'event_date')));
      el.addEventListener('mouseleave', hideTooltip);
      if (vis.dim !== 'event_date') {
        onActivate(el, () => toggleCrossFilter(vis.dim, d.label));
      }
    });
  }

  // Chart members, legend rows, and table rows that cross-filter can be
  // reached with Tab and used with Enter or Space, like a button.
  function keyAttrs(label) {
    return ` tabindex="0" role="button" aria-label="Filter by ${escAttr(label)}"`;
  }
  function memberKeyAttrs(vis, label) {
    return vis.dim === 'event_date' ? '' : keyAttrs(label);
  }
  // A donut member appears twice (slice and legend row); only the legend row is
  // a tab stop, so the slice stays clickable without a second stop.
  function sliceKeyAttrs(vis, label) {
    return vis.dim === 'event_date' ? '' :
        ` tabindex="-1" role="button" aria-label="Filter by ${escAttr(label)}"`;
  }
  function onActivate(el, fn) {
    el.addEventListener('click', fn);
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        if (e.preventDefault) e.preventDefault();
        fn();
      }
    });
  }

  // Table rows are not focusable (the cell button is), so they only need the
  // mouse handlers; keyboard activation is the button's.
  function bindSeriesEvents(elements, items, vis, {keyboard = true} = {}) {
    elements.forEach((el) => {
      const d = items[Number(el.dataset.idx)];
      const fn = () => toggleCrossFilter(vis.dim, d.label);
      if (keyboard) onActivate(el, fn);
      else el.addEventListener('click', fn);
      el.addEventListener('mousemove', (e) => showTooltip(e,
          tooltipHtml(d, vis.metric, null, vis.dim !== 'event_date')));
      el.addEventListener('mouseleave', hideTooltip);
    });
  }

  function topItems(series, vis, limit) {
    return vis.dim === 'event_date' ? series.slice(-limit) :
                                      series.slice(0, limit);
  }

  function gradientId() {
    return newId('grad');
  }

  function renderBarChart(container, series, vis) {
    const limit = visualLimit(vis) || VISUAL_LIMITS.bar;
    const items = topItems(series, vis, limit);
    if (!items.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    const W = 460, H = 215, padL = 56, padR = 12, padT = 16, padB = 54;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const maxVal = Math.max(1, ...items.map((d) => d.value)) * 1.12;
    const step = plotW / items.length;
    const barW = Math.min(44, step * 0.64);
    const active = state.crossFilters[vis.dim];

    let grid = '';
    for (let g = 0; g <= 3; g++) {
      const y = padT + (g / 3) * plotH;
      grid += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" ` +
          'stroke="var(--border)" stroke-dasharray="3,3"/>' +
          `<text x="${padL - 6}" y="${y + 4}" text-anchor="end" ` +
          `fill="var(--muted-foreground)" font-size="10">${
              escHtml(fmtMetric(vis.metric, maxVal * (1 - g / 3)))}</text>`;
    }
    let bars = '';
    items.forEach((d, i) => {
      const bh = Math.max(2, (d.value / maxVal) * plotH);
      const x = padL + i * step + (step - barW) / 2;
      const y = padT + plotH - bh;
      const opacity = active && active !== d.label ? '0.32' : '1';
      const short = d.label.length > 14 ? d.label.slice(0, 13) + '…' : d.label;
      bars += `<g class="chart-bar" data-idx="${i}" opacity="${opacity}"${
          memberKeyAttrs(vis, d.label)}>` +
          `<rect x="${x}" y="${y}" width="${barW}" height="${bh}" rx="3" ` +
          `fill="${CHART_COLORS[i % CHART_COLORS.length]}"/>` +
          `<text x="${x + barW / 2}" y="${y - 4}" text-anchor="middle" ` +
          'fill="var(--foreground)" font-size="10" font-weight="600">' +
          `${escHtml(fmtMetric(vis.metric, d.value))}</text>` +
          `<text x="${x + barW / 2}" y="${padT + plotH + 14}" ` +
          'text-anchor="middle" fill="var(--muted-foreground)" font-size="10">' +
          `${escHtml(short)}</text></g>`;
    });
    container.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;` +
        `height:208px;overflow:visible;" role="img">${grid}${bars}</svg>`;
    bindSeriesEvents(container.querySelectorAll('.chart-bar'), items, vis);
  }

  function renderHBarChart(container, series, vis) {
    const limit = visualLimit(vis) || VISUAL_LIMITS.hbar;
    const items = topItems(series, vis, limit);
    if (!items.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    const maxVal = Math.max(1, ...items.map((d) => d.value));
    const active = state.crossFilters[vis.dim];
    container.innerHTML = '<div class="hbar-list">' +
        items.map((d, i) => {
          const pct = Math.max(2, (d.value / maxVal) * 100);
          const opacity = active && active !== d.label ? '0.35' : '1';
          return `<div class="chart-bar" style="opacity:${opacity}" ` +
              `data-idx="${i}"${memberKeyAttrs(vis, d.label)}><div class="hbar-meta">` +
              `<span class="truncate" style="font-weight:500;" title="${
                  escAttr(d.label)}">${escHtml(d.label)}</span>` +
              '<span class="mono tabular" style="color:var(--muted-foreground);' +
              `flex-shrink:0;">${escHtml(fmtMetric(vis.metric, d.value))}</span>` +
              '</div><div class="hbar-track"><div class="hbar-fill" ' +
              `style="width:${pct.toFixed(1)}%;background:${
                  CHART_COLORS[i % CHART_COLORS.length]}"></div></div></div>`;
        }).join('') +
        '</div>';
    bindSeriesEvents(container.querySelectorAll('.chart-bar'), items, vis);
  }

  function isAdditiveMetric(metric) {
    const m = METRICS[metric];
    return Boolean(m && /^(COUNT\(\*\)|COUNTIF\(|SUM\()/.test(m.sql));
  }

  // A distinct count (LLM calls, tool invocations, sessions, ...). Its
  // groups can share members (one tool invocation can use two tools), so
  // folded groups are counted again together rather than summed.
  function isDistinctCountMetric(metric) {
    const m = METRICS[metric];
    return Boolean(m && /^COUNT\(DISTINCT /.test(m.sql));
  }

  // Counts and sums: pies of these show shares, a total, and an "Other" slice.
  function isCountMetric(metric) {
    return isAdditiveMetric(metric) || isDistinctCountMetric(metric);
  }

  // A donut with its own limit is a top-N chart ("Top 5 Users"): it shows
  // exactly that many members and no "Other" slice, as
  // group_remaining_as_others: false in spec/product_contract.yaml asks.
  // Other donuts of a count or sum fold the tail into "Other".
  function foldsOther(vis) {
    return !vis.limit && vis.dim !== 'event_date' && isCountMetric(vis.metric);
  }

  function renderDonutChart(container, series, vis, rows) {
    const MAX_SLICES = visualLimit(vis) || DONUT_SLICES;
    const additive = isCountMetric(vis.metric);
    const distinct = isDistinctCountMetric(vis.metric);
    const rowsOf = (labels) => (rows || []).filter((r) => labels.has(String(r[vis.dim] ?? '')));
    const positive = series.filter((d) => isNum(d.value) && d.value > 0);
    if (!positive.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    let items = topItems(positive, vis, MAX_SLICES);
    if (foldsOther(vis) && positive.length > MAX_SLICES) {
      const rest = positive.slice(MAX_SLICES - 1);
      items = positive.slice(0, MAX_SLICES - 1);
      // A distinct count is counted again over the folded members' rows, so
      // a member shared by two folded groups counts once, as in the SQL.
      const otherValue = distinct ?
          summarize(rowsOf(new Set(rest.map((d) => d.label))))[vis.metric] :
          rest.reduce((a, d) => a + d.value, 0);
      items.push({label: `Other (${rest.length})`, value: otherValue, isOther: true});
    }
    // Shares are of the slices drawn, so the ring is always full.
    const total = items.reduce((a, d) => a + d.value, 0) || 1;
    // The centre total of a distinct count is the distinct count over the rows
    // of the slices drawn: every member when the tail folds into "Other", or
    // only the drawn members of a top-N or unfolded pie. Rows with no value for
    // the dimension are in no slice, so they are left out too. Slices can share
    // members, so it can be less than their sum, and its label says so.
    const drawnLabels = new Set(
        (foldsOther(vis) && positive.length > MAX_SLICES ? positive : items)
            .filter((d) => !d.isOther).map((d) => d.label));
    const centreTotal = distinct && rows ?
        summarize(rowsOf(drawnLabels))[vis.metric] : total;
    const centreLabel = distinct ? 'Distinct total' : 'Total';
    const active = state.crossFilters[vis.dim];
    const R = 64, r = 40, cx = 82, cy = 82;
    let angle = -Math.PI / 2;

    const slices = items.map((d, i) => {
      const frac = Math.max(0.005, d.value / total);
      const a1 = angle;
      const a2 = angle + frac * Math.PI * 2;
      angle = a2;
      const large = frac > 0.5 ? 1 : 0;
      const path = frac >= 0.995 ?
          `M ${cx} ${cy - R} A ${R} ${R} 0 1 1 ${cx - 0.01} ${cy - R} Z ` +
              `M ${cx} ${cy - r} A ${r} ${r} 0 1 0 ${cx - 0.01} ${cy - r} Z` :
          `M ${cx + R * Math.cos(a1)} ${cy + R * Math.sin(a1)} ` +
              `A ${R} ${R} 0 ${large} 1 ${cx + R * Math.cos(a2)} ${
                  cy + R * Math.sin(a2)} ` +
              `L ${cx + r * Math.cos(a2)} ${cy + r * Math.sin(a2)} ` +
              `A ${r} ${r} 0 ${large} 0 ${cx + r * Math.cos(a1)} ${
                  cy + r * Math.sin(a1)} Z`;
      const opacity = active && active !== d.label ? '0.3' : '1';
      const fill = d.isOther ? 'var(--muted-foreground)' :
                               CHART_COLORS[i % CHART_COLORS.length];
      const cls = d.isOther ? 'chart-slice-other' : 'chart-slice';
      return `<path d="${path}" fill="${fill}" ` +
          `opacity="${opacity}" class="${cls}" data-idx="${i}"${
              d.isOther ? '' : sliceKeyAttrs(vis, d.label)}/>`;
    }).join('');

    const legend = items.map((d, i) => {
      const opacity = active && active !== d.label ? '0.4' : '1';
      const swatch = d.isOther ? 'var(--muted-foreground)' :
                                 CHART_COLORS[i % CHART_COLORS.length];
      const shown = additive ? `${((d.value / total) * 100).toFixed(1)}%` :
                               fmtMetric(vis.metric, d.value);
      const cls = d.isOther ? ' donut-legend-row-other' : '';
      return `<div class="donut-legend-row${cls}" style="opacity:${opacity}" ` +
          `data-idx="${i}"${d.isOther ? '' : memberKeyAttrs(vis, d.label)}>` +
          '<div style="display:flex;align-items:center;gap:6px;' +
          'min-width:0;"><span class="legend-swatch" style="background:' +
          `${swatch}"></span>` +
          `<span class="truncate" title="${escAttr(d.label)}">${
              escHtml(d.label)}</span></div>` +
          '<span class="mono tabular" style="color:var(--muted-foreground);' +
          `flex-shrink:0;">${escHtml(shown)}</span></div>`;
    }).join('');

    const centre = additive && METRICS[vis.metric].fmt === 'count' ?
        `<text x="${cx}" y="${cy - 2}" text-anchor="middle" ` +
            'fill="var(--foreground)" font-size="13" font-weight="700">' +
            `${escHtml(fmtCount(centreTotal))}</text><text x="${cx}" y="${cy + 13}" ` +
            'text-anchor="middle" fill="var(--muted-foreground)" ' +
            `font-size="9">${centreLabel}</text>` :
        '';
    container.innerHTML = '<div class="donut-wrap"><svg viewBox="0 0 164 164" ' +
        'style="width:160px;height:160px;flex-shrink:0;margin:0 auto;" ' +
        `role="img">${slices}${centre}</svg>` +
        `<div class="donut-legend">${legend}</div></div>`;
    bindSeriesEvents(container.querySelectorAll('.chart-slice'), items, vis);
    bindSeriesEvents(
        container.querySelectorAll('.donut-legend-row:not(.donut-legend-row-other)'),
        items, vis);
  }

  function renderSeriesTable(container, series, vis) {
    // The same row count as the SQL's LIMIT.
    const items = topItems(series, vis, visualLimit(vis) || ROW_LIST_LIMIT);
    if (!items.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    const sec = vis.secondaryMetric;
    container.innerHTML = '<div class="data-table-wrap custom-scroll">' +
        '<table class="data-table"><thead><tr>' +
        `<th>${escHtml(DIMENSIONS[vis.dim] || vis.dim)}</th>` +
        `<th class="text-right">${escHtml(metricLabel(vis.metric))}</th>` +
        (sec ? `<th class="text-right">${escHtml(metricLabel(sec))}</th>` : '') +
        '</tr></thead><tbody>' +
        items.map((d, i) => `<tr style="cursor:pointer;" data-idx="${i}">` +
            `<td class="mono truncate" style="max-width:200px;" title="${
                escAttr(d.label)}">${vis.dim === 'event_date' ? escHtml(d.label) :
                cellButton(d.label, `data-idx="${i}"`)}</td>` +
            `<td class="text-right mono tabular">${
                escHtml(fmtMetric(vis.metric, d.value))}</td>` +
            (sec ? `<td class="text-right mono tabular">${
                escHtml(fmtMetric(sec, d.secondary))}</td>` : '') +
            '</tr>').join('') +
        '</tbody></table></div>';
    bindSeriesEvents(container.querySelectorAll('tr[data-idx]'), items, vis,
        {keyboard: false});
    bindCellButtons(container.querySelectorAll('button[data-idx]'),
        (btn) => toggleCrossFilter(vis.dim, items[Number(btn.dataset.idx)].label));
  }

  // A button inside a table cell that cross-filters, so keyboard users can
  // reach it while the row keeps its table semantics for screen readers.
  function cellButton(label, attrs) {
    return `<button type="button" class="cell-filter" ${attrs} aria-label="Filter by ${
        escAttr(label)}">${escHtml(label)}</button>`;
  }

  function bindCellButtons(buttons, fn) {
    buttons.forEach((btn) => btn.addEventListener('click', (e) => {
      // The row's own click handler would toggle the filter a second time.
      if (e && e.stopPropagation) e.stopPropagation();
      fn(btn);
    }));
  }

  // Rows with an agent cross-filter to it. A row with no agent isn't
  // clickable: filtering on '' would show a blank pill and emit
  // WHERE agent = '', which misses NULL agents.
  function agentRowAttrs(r) {
    return r.agent ? ` style="cursor:pointer;" data-agent="${escAttr(r.agent)}"` : '';
  }

  // The agent cell: a filter button when the row has an agent.
  function agentCell(r, maxWidth) {
    return `<td class="mono truncate" style="max-width:${maxWidth}px;" title="${
        escAttr(r.agent)}">${r.agent ?
        cellButton(r.agent, `data-agent-filter="${escAttr(r.agent)}"`) : ''}</td>`;
  }

  function bindAgentRows(container) {
    container.querySelectorAll('tr[data-agent]').forEach((tr) => {
      if (tr.dataset.agent) {
        tr.addEventListener('click', () => toggleCrossFilter('agent', tr.dataset.agent));
      }
    });
    bindCellButtons(container.querySelectorAll('button[data-agent-filter]'),
        (btn) => toggleCrossFilter('agent', btn.dataset.agentFilter));
  }

  function renderTableVisual(container, rows, vis) {
    if (vis.traceInspector) {
      const slice = [...rows].sort((a, b) => tsKey(b) - tsKey(a))
          .slice(0, ROW_LIST_LIMIT);
      if (!slice.length) {
        container.innerHTML = emptyStateHtml();
        return;
      }
      container.innerHTML = '<div class="data-table-wrap custom-scroll">' +
          '<table class="data-table"><thead><tr><th>Timestamp</th>' +
          '<th>Event type</th><th>Agent</th><th>User</th>' +
          '<th>Trace ID</th><th>Span ID</th><th>Status</th>' +
          '<th class="text-right">Latency</th></tr></thead><tbody>' +
          slice.map((r) => `<tr${agentRowAttrs(r)}>` +
              `<td class="mono" style="white-space:nowrap;">${
                  escHtml(r.timestamp.slice(0, 19).replace('T', ' '))}</td>` +
              `<td>${escHtml(r.event_type)}</td>` +
              agentCell(r, 130) +
              `<td class="mono truncate" style="max-width:110px;" title="${
                  escAttr(r.user_id)}">${escHtml(r.user_id)}</td>` +
              `<td class="mono truncate" style="max-width:120px;" title="${
                  escAttr(r.trace_id)}">${escHtml(r.trace_id)}</td>` +
              `<td class="mono truncate" style="max-width:120px;" title="${
                  escAttr(r.span_id)}">${escHtml(r.span_id)}</td>` +
              `<td>${escHtml(r.status)}</td>` +
              `<td class="text-right mono tabular">${
                  escHtml(fmtMs(r.total_ms))}</td></tr>`).join('') +
          '</tbody></table></div>';
      bindAgentRows(container);
      return;
    }

    const callTypes = new Set(
        ['LLM_RESPONSE', 'LLM_ERROR', 'TOOL_COMPLETED', 'TOOL_ERROR']);
    let list = rows.filter((r) => callTypes.has(r.event_type) &&
                                  (!vis.errorsOnly || isErrorRow(r)));
    if (vis.errorsOnly) {
      list.sort((a, b) => tsKey(b) - tsKey(a));
    } else {
      list = list.filter((r) => isNum(r.total_ms));
      list.sort((a, b) => b.total_ms - a.total_ms);
    }
    const slice = list.slice(0, ROW_LIST_LIMIT);
    if (!slice.length) {
      container.innerHTML = emptyStateHtml();
      return;
    }
    const detail = vis.errorsOnly ? 'Error' : 'Tool / model';
    container.innerHTML = '<div class="data-table-wrap custom-scroll">' +
        '<table class="data-table"><thead><tr><th>Agent</th><th>Event</th>' +
        `<th>${detail}</th><th class="text-right">Latency</th></tr></thead>` +
        '<tbody>' +
        slice.map((r) => {
          const info = vis.errorsOnly ? r.error_message : (r.tool || r.model);
          return `<tr${agentRowAttrs(r)}>` +
              agentCell(r, 130) +
              `<td>${escHtml(r.event_type)}</td>` +
              `<td class="truncate" style="max-width:200px;" title="${
                  escAttr(info)}">${escHtml(info)}</td>` +
              `<td class="text-right mono tabular">${escHtml(fmtMs(r.total_ms))}</td>` +
              '</tr>';
        }).join('') +
        '</tbody></table></div>';
    bindAgentRows(container);
  }

  function renderVisualInto(container, vis) {
    if (isRowList(vis)) {
      renderTableVisual(container, filterRows(), vis);
      return;
    }
    const rows = filterRows({ignoreField: vis.dim});
    const series = aggregateBy(rows, vis.dim, vis.metric, vis.secondaryMetric,
        vis.type === 'line');
    if (vis.type === 'table') renderSeriesTable(container, series, vis);
    else if (vis.type === 'line') {
      const limit = visualLimit(vis);
      renderLineChart(container, limit ? series.slice(0, limit) : series, vis);
    }
    else if (vis.type === 'donut') renderDonutChart(container, series, vis, rows);
    else if (vis.type === 'hbar') renderHBarChart(container, series, vis);
    else renderBarChart(container, series, vis);
  }

  // ---------------------------------------------------------------------------
  // Page rendering
  // ---------------------------------------------------------------------------
  function activePage() {
    return state.pages.find((p) => p.id === state.activePageId) || state.pages[0];
  }

  function changeText(metric, current, previous) {
    if (!isNum(current) || !isNum(previous)) return {text: '--', tone: 'neutral'};
    const kind = METRICS[metric].fmt;
    let delta;
    let text;
    if (kind === 'pct') {
      delta = current - previous;
      text = `${delta >= 0 ? '+' : ''}${delta.toFixed(1)} pts`;
    } else {
      if (previous === 0) return {text: '--', tone: 'neutral'};
      delta = ((current - previous) / previous) * 100;
      text = `${delta >= 0 ? '+' : ''}${delta.toFixed(1)}%`;
    }
    const better = METRICS[metric].better;
    let tone = 'neutral';
    if (better && Math.abs(delta) >= 0.05) {
      tone = (delta > 0) === (better === 'up') ? 'good' : 'bad';
    }
    return {text, tone};
  }

  function buildNarrative(s, rows) {
    const filters = Object.entries(state.crossFilters);
    const scope = filters.length ?
        ` (filtered to ${filters.map(([k, v]) => `<b>${
            escHtml(k === FAILED_FILTER ? 'failed calls only' :
                `${filterLabel(k)} = ${v}`)}</b>`).join(', ')})` :
        '';
    const busiest = aggregateBy(rows, 'agent', 'llm_calls')[0];
    const slowest = aggregateBy(rows, 'model', 'p95_llm_latency')[0];
    let text = `Over the last <b>${state.slicers.days} days</b>${scope}, agents ` +
        `handled <b>${escHtml(fmtCount(s.sessions))}</b> sessions from ` +
        `<b>${escHtml(fmtCount(s.users))}</b> users, with ` +
        `<b>${escHtml(fmtCount(s.llm_calls))}</b> LLM calls and ` +
        `<b>${escHtml(fmtCount(s.tool_calls))}</b> tool calls. ` +
        `P95 LLM latency is <b>${escHtml(fmtMs(s.p95_llm_latency))}</b> ` +
        `(average time to first token ${escHtml(fmtMs(s.avg_ttft))}), and ` +
        `<b>${escHtml(fmtPct(s.error_rate))}</b> of LLM and tool calls failed. ` +
        `The prompt cache served <b>${escHtml(fmtPct(s.cache_hit_rate))}</b> ` +
        `of prompt tokens.`;
    if (busiest) {
      text += ` The busiest agent is <b>${escHtml(busiest.label)}</b> (${
          escHtml(fmtCount(busiest.value))} LLM calls)`;
      text += slowest ? `, and <b>${escHtml(slowest.label)}</b> has the ` +
              `highest P95 latency (${escHtml(fmtMs(slowest.value))}).` :
                        '.';
    }
    return text;
  }

  let focusedVis = null;

  function renderFocus() {
    document.getElementById('focusTitle').textContent = focusedVis.title;
    const body = document.getElementById('focusBody');
    body.innerHTML = '';
    renderVisualInto(body, focusedVis);
  }

  // Opening a dialog moves focus into it, and closing it returns focus to
  // the control that opened it.
  const modalOpeners = {};
  function openModal(id, opener, focusId, visId) {
    modalOpeners[id] = opener ? {node: opener, visId} : null;
    document.getElementById(id).classList.remove('hidden');
    const target = document.getElementById(focusId);
    if (target && target.focus) target.focus();
  }

  function closeModal(id) {
    document.getElementById(id).classList.add('hidden');
    if (id === 'focusModal') focusedVis = null;
    const opener = modalOpeners[id];
    modalOpeners[id] = null;
    if (!opener) return;
    // A cross-filter inside the Focus dialog redraws the cards, which
    // replaces the opener; find the new Focus button for the same visual.
    let node = opener.node;
    if (node.isConnected === false && opener.visId && document.querySelector) {
      node = document.querySelector(`[data-focus="${opener.visId}"]`) || node;
    }
    if (node && node.focus) node.focus();
  }

  function renderAll() {
    const page = activePage();
    const rows = filterRows();
    const summary = summarize(rows);
    const previous = summarize(filterRows({previousWindow: true}));

    const filterKeys = Object.keys(state.crossFilters);
    const filterBar = document.getElementById('filterBar');
    filterBar.classList.toggle('hidden', !filterKeys.length);
    document.getElementById('filterPills').innerHTML = filterKeys.map((k) =>
        `<span class="filter-pill"><span style="color:var(--muted-foreground);">` +
        `${escHtml(filterLabel(k))}:</span><span style="font-weight:500;">${
            escHtml(filterValue(k, state.crossFilters[k]))}</span>` +
        `<button type="button" data-rm-filter="${escAttr(k)}" aria-label="Remove ${
            escAttr(filterLabel(k))} filter">×</button></span>`).join('');
    document.querySelectorAll('[data-rm-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        delete state.crossFilters[btn.dataset.rmFilter];
        renderAll();
      });
    });

    document.getElementById('pageTitle').textContent = page.title;
    document.getElementById('pageSubtitle').textContent = page.subtitle;
    document.getElementById('smartNarrative').innerHTML = buildNarrative(summary, rows);

    const toneColor = {
      good: 'var(--success)', bad: 'var(--error)', neutral: 'var(--muted-foreground)',
    };
    document.getElementById('kpiGrid').innerHTML = page.kpis.map((k) => {
      const change = changeText(k, summary[k], previous[k]);
      const sub = KPI_SUBTITLES[k] ? KPI_SUBTITLES[k](summary) : '';
      return '<div class="kpi-card"><div class="kpi-top">' +
          `<span class="kpi-label truncate">${escHtml(metricLabel(k))}</span>` +
          `<span class="mono" title="Change from the previous ${
              state.slicers.days} days" style="font-weight:600;color:${
              toneColor[change.tone]};flex-shrink:0;">${escHtml(change.text)}</span>` +
          `</div><div class="kpi-value tabular">${
              escHtml(fmtMetric(k, summary[k]))}</div>` +
          `<div class="kpi-sub truncate" title="${escAttr(sub)}">${
              escHtml(sub)}</div></div>`;
    }).join('');

    const grid = document.getElementById('visualsGrid');
    grid.innerHTML = '';
    page.visuals.forEach((vis, index) => {
      const card = document.createElement('div');
      const span = vis.span >= 12 ? 'span-12' : vis.span >= 7 ? 'span-7' :
          vis.span === 5 ? 'span-5' : 'span-6';
      card.className = `vis-card ${span}${vis.isNew ? ' widget-highlight' : ''}`;
      delete vis.isNew;
      const types = isRowList(vis) ? ['table'] :
                                     ['bar', 'hbar', 'line', 'donut', 'table'];
      const typeLabel = (t) => (t === 'line' ? 'TIME SERIES' :
          t === 'donut' ? 'PIE / DONUT' : t.toUpperCase());
      card.innerHTML = '<div class="vis-header">' +
          `<h3 class="vis-title truncate" title="${escAttr(vis.title)}">${
              escHtml(vis.title)}</h3><div class="vis-tools">` +
          `<select class="vis-type-select" aria-label="Chart type">${
              types.map((t) => `<option value="${t}"${
                  vis.type === t ? ' selected' : ''}>${typeLabel(t)}</option>`)
                  .join('')}</select>` +
          `<button type="button" class="btn btn-sm btn-ghost" data-focus="${
              escAttr(vis.id)}" ` +
          'title="Focus" aria-label="Focus">⤢</button>' +
          '<button type="button" class="btn btn-sm btn-ghost" data-remove ' +
          'title="Remove" aria-label="Remove">×</button></div></div>' +
          '<div class="vis-body"></div>';
      grid.appendChild(card);
      renderVisualInto(card.querySelector('.vis-body'), vis);

      card.querySelector('select').addEventListener('change', (e) => {
        vis.type = e.target.value;
        renderAll();
      });
      card.querySelector('[data-remove]').addEventListener('click', () => {
        page.visuals.splice(index, 1);
        renderAll();
      });
      const focusButton = card.querySelector('[data-focus]');
      focusButton.addEventListener('click', () => {
        focusedVis = vis;
        renderFocus();
        openModal('focusModal', focusButton, 'btnCloseFocus', vis.id);
      });
    });
    // A cross-filter clicked inside the focus dialog redraws it too.
    if (focusedVis) {
      if (page.visuals.includes(focusedVis)) renderFocus();
      else closeModal('focusModal');
    }

    const tabs = document.getElementById('pageTabs');
    // Each tab is a button, so it can be reached and opened from the keyboard.
    tabs.innerHTML = state.pages.map((p) =>
        `<div class="page-tab${p.id === page.id ? ' active' : ''}">` +
        `<button type="button" class="page-tab-label truncate" data-tab="${
            escAttr(p.id)}"${p.id === page.id ? ' aria-current="page"' : ''}>${
            escHtml(p.title)}</button>${state.pages.length > 1 ?
            `<button type="button" class="page-tab-close" data-close-tab="${
                escAttr(p.id)}" aria-label="Close page ${escAttr(p.title)}">×</button>` :
            ''}</div>`).join('');
    tabs.querySelectorAll('[data-tab]').forEach((el) => {
      el.addEventListener('click', () => {
        state.activePageId = el.dataset.tab;
        renderAll();
      });
    });
    tabs.querySelectorAll('[data-close-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.closeTab;
        state.pages = state.pages.filter((p) => p.id !== id);
        if (state.activePageId === id) state.activePageId = state.pages[0].id;
        renderAll();
      });
    });

    if (state.activeView === 'table') renderExplorer();
  }

  // ---------------------------------------------------------------------------
  // Explorer, schema, and control options
  // ---------------------------------------------------------------------------
  const EXPLORER_COLUMNS = [
    'timestamp', 'event_type', 'agent', 'model', 'tool', 'user_id', 'session_id',
    'total_ms', 'ttft_ms', 'total_tokens', 'status', 'error_message',
  ];

  function explorerRows() {
    const query = document.getElementById('tableSearch').value.trim().toLowerCase();
    const rows = filterRows();
    if (!query) return rows;
    return rows.filter((r) => EXPLORER_COLUMNS.some(
        (c) => String(r[c] ?? '').toLowerCase().includes(query)));
  }

  function renderExplorer() {
    const rows = explorerRows();
    document.getElementById('explorerHead').innerHTML = '<tr>' +
        EXPLORER_COLUMNS.map((c) => `<th style="white-space:nowrap;">${c}</th>`)
            .join('') +
        '</tr>';
    const slice = rows.slice(0, 150);
    document.getElementById('explorerBody').innerHTML = slice.map((r) => '<tr>' +
        EXPLORER_COLUMNS.map((c) => `<td class="mono truncate" style="max-width:220px;" ` +
            `title="${escAttr(r[c])}">${escHtml(r[c])}</td>`).join('') +
        '</tr>').join('');
    document.getElementById('explorerFoot').innerHTML =
        `<span>Showing ${slice.length} of ${rows.length} filtered rows</span>` +
        '<span>Source: agent_events</span>';
  }

  function renderSchema() {
    const columns = [
      ['event_id', 'STRING, newer plugin versions only'],
      ['timestamp', 'TIMESTAMP, required'],
      ['event_type', 'STRING, e.g. LLM_RESPONSE'],
      ['agent', 'STRING'],
      ['session_id', 'STRING'],
      ['invocation_id', 'STRING'],
      ['user_id', 'STRING'],
      ['trace_id', 'STRING'],
      ['span_id', 'STRING'],
      ['parent_span_id', 'STRING'],
      ['content', 'JSON: tool, args, response'],
      ['content_parts', 'REPEATED RECORD: mime_type, text, uri, object_ref'],
      ['attributes', 'JSON: model, usage_metadata'],
      ['latency_ms', 'JSON: total_ms, time_to_first_token_ms'],
      ['status', 'STRING'],
      ['error_message', 'STRING'],
      ['is_truncated', 'BOOL'],
    ];
    const item = ([name, desc]) => '<div class="schema-col-item">' +
        `<span class="mono truncate">${escHtml(name)}</span>` +
        '<span class="mono" style="color:var(--muted-foreground);flex-shrink:0;">' +
        `${escHtml(desc)}</span></div>`;
    document.getElementById('schemaEventsList').innerHTML = columns.map(item).join('');
    document.getElementById('metricDefsList').innerHTML = Object.entries(METRICS)
        .map(([id, m]) => '<div class="schema-col-item" style="flex-direction:column;' +
            `align-items:flex-start;"><span class="mono">${escHtml(id)}</span>` +
            '<span class="mono" style="color:var(--muted-foreground);' +
            `white-space:normal;">${escHtml(m.sql)}</span></div>`)
        .join('');
  }

  function fillSelect(id, values, selected) {
    const select = document.getElementById(id);
    select.innerHTML = '<option value="ALL">All</option>' +
        values.map((v) => `<option value="${escAttr(v)}">${escHtml(v)}</option>`)
            .join('');
    select.value = values.includes(selected) ? selected : 'ALL';
    return select.value;
  }

  function refreshSlicerOptions() {
    state.slicers.agent =
        fillSelect('slicerAgent', distinctValues('agent'), state.slicers.agent);
    state.slicers.model =
        fillSelect('slicerModel', distinctValues('model'), state.slicers.model);
  }

  // ---------------------------------------------------------------------------
  // Copilot chat
  // ---------------------------------------------------------------------------
  const STARTER_PROMPTS = [
    {label: 'Token Consumption', prompt: 'Token consumption and cache hit rate by agent'},
    {label: 'Agent & Sessions', prompt: 'Agent and sessions overview with traces for the last 7 days'},
    {label: 'Tool Usage', prompt: 'Tool usage: tool calls by agent and the tool mix'},
    {label: 'LLM Interactions', prompt: 'LLM interactions and model usage over time'},
    {label: 'User Analytics', prompt: 'User analytics: top users by sessions and events'},
    {label: 'Latency', prompt: 'Show p95 LLM latency and time to first token by model'},
    {label: 'Errors', prompt: 'Which tools fail most, with recent error messages'},
    {label: 'Trace Inspector', prompt: 'Open trace inspector for recent events'},
  ];

  function appendChatMessage(role, html, steps) {
    const box = document.getElementById('chatMessages');
    const row = document.createElement('div');
    row.className = `msg-row ${role}`;
    const bubble = document.createElement('div');
    bubble.className = 'msg-bubble';
    if (role === 'user') {
      bubble.textContent = html;
    } else {
      bubble.innerHTML = html + (steps && steps.length ?
          '<details class="msg-steps"><summary style="cursor:pointer;">How this ' +
              `page was built (${steps.length} steps)</summary><ul>${
                  steps.map((s) => `<li>${escHtml(s)}</li>`).join('')}</ul></details>` :
          '');
    }
    row.appendChild(bubble);
    box.appendChild(row);
    box.scrollTop = box.scrollHeight;
  }

  function applyPlanFilters(plan) {
    if (plan.days) {
      state.slicers.days = plan.days;
      document.getElementById('slicerDate').value = String(plan.days);
    }
    for (const [field, value] of Object.entries(plan.filters || {})) {
      if (field === 'agent' || field === 'model') {
        state.slicers[field] = value;
      } else {
        state.crossFilters[field] = value;
      }
    }
    refreshSlicerOptions();
  }

  function handlePrompt(text) {
    const prompt = text.trim();
    if (!prompt) return;
    appendChatMessage('user', prompt);
    const plan = compilePrompt(prompt);
    applyPlanFilters(plan);
    if (plan.action === 'create_page') {
      state.pages.push(plan.page);
      state.activePageId = plan.page.id;
    } else if (plan.action === 'add_visual') {
      activePage().visuals.unshift(plan.visual);
    } else if (plan.action === 'switch_chart') {
      activePage().visuals.forEach((v) => {
        if (!isRowList(v)) v.type = plan.chartType;
      });
    }
    switchView('report');
    appendChatMessage('agent', plan.reply, plan.steps);
    renderAll();
  }

  // ---------------------------------------------------------------------------
  // Import
  // ---------------------------------------------------------------------------
  function parseJsonColumn(value) {
    if (value === null || value === undefined || value === '') return {};
    if (typeof value === 'object') return value;
    if (typeof value === 'number') return {total_ms: value};
    try {
      const parsed = JSON.parse(value);
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (e) {
      return {};
    }
  }

  function toNumber(value) {
    if (value === null || value === undefined || value === '') return null;
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  // A nanosecond epoch has more digits than a double holds exactly, so its
  // milliseconds and microseconds are read from the digits themselves.
  const NANO_EPOCH_RE = /^\+?\d{18,19}$/;
  const isNanoEpoch = (t) => NANO_EPOCH_RE.test(t) && Math.abs(Number(t)) >= 1e17;

  function timestampMicros(value, ms) {
    const t = String(value).trim();
    if (isNanoEpoch(t)) {
      const digits = t.replace(/^\+/, '');
      return Number(digits.slice(-6, -3));
    }
    if (/^[+-]?\d+(\.\d+)?(e[+-]?\d+)?$/i.test(t)) {
      return Math.round((ms - Math.floor(ms)) * 1000) % 1000;
    }
    const frac = t.match(/:\d{2}\.(\d+)/);
    return frac ? Number((frac[1] + '000000').slice(3, 6)) : 0;
  }

  function tsKey(r) {
    return r.ts_us ?? Date.parse(r.timestamp) * 1000;
  }

  // Years 0000 to 9999, so event_date (the first 10 characters of the ISO
  // string) is always YYYY-MM-DD.
  const MIN_DATE_MS = -62167219200000;
  const MAX_DATE_MS = 253402300799999;

  function inDateRange(ms) {
    return ms >= MIN_DATE_MS && ms <= MAX_DATE_MS ? ms : NaN;
  }

  function parseTimestamp(value) {
    const t = String(value).trim();
    if (isNanoEpoch(t)) {
      const digits = t.replace(/^\+/, '');
      return inDateRange(Number(digits.slice(0, -6)));
    }
    if (/^[+-]?\d+(\.\d+)?(e[+-]?\d+)?$/i.test(t)) {
      // Epoch seconds, milliseconds, microseconds, or nanoseconds, by size.
      const n = Number(t);
      const abs = Math.abs(n);
      if (abs >= 1e19) return NaN;
      const ms = abs >= 1e17 ? n / 1e6 : abs >= 1e14 ? n / 1000 :
          abs >= 1e11 ? n : n * 1000;
      return inDateRange(ms);
    }
    const m = t.match(
        /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?:\s*(?:UTC|Z))?$/i);
    if (m) return inDateRange(Date.parse(`${m[1]}T${m[2]}Z`));
    const o = t.match(
        /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*([+-])(\d{2}):?(\d{2})?$/);
    if (o) {
      return inDateRange(
          Date.parse(`${o[1]}T${o[2]}${o[3]}${o[4]}:${o[5] || '00'}`));
    }
    return inDateRange(Date.parse(t.replace(/^(\d{4}-\d{2}-\d{2}) /, '$1T')));
  }

  function normalizeRow(r, index) {
    if (!r || typeof r !== 'object' || Array.isArray(r)) return null;
    const ts = r.timestamp;
    if (ts === null || ts === undefined || ts === '') return null;
    const ms = parseTimestamp(ts);
    if (Number.isNaN(ms)) return null;
    const micros = timestampMicros(ts, ms);
    const isoMs = new Date(Math.floor(ms)).toISOString();
    const iso = micros ? isoMs.replace('Z', String(micros).padStart(3, '0') + 'Z') :
                         isoMs;
    const latency = parseJsonColumn(r.latency_ms);
    const attributes = parseJsonColumn(r.attributes);
    const usage = attributes.usage_metadata || {};
    const content = parseJsonColumn(r.content);
    const contentUsage =
        content.usage && typeof content.usage === 'object' ? content.usage : {};
    const text = (v) => (v === null || v === undefined ? '' : String(v));
    // The first value that is present: an empty top-level column (as a CSV
    // writes it) doesn't hide a nested latency_ms or usage_metadata value.
    const first = (...values) =>
        values.find((v) => v !== null && v !== undefined && v !== '');
    return {
      timestamp: iso,
      ts_us: Math.floor(ms) * 1000 + micros,
      event_date: iso.slice(0, 10),
      event_type: text(r.event_type) || 'UNKNOWN',
      agent: text(r.agent),
      model: text(r.model || attributes.model || attributes.model_version),
      tool: text(r.tool || content.tool || content.tool_name),
      user_id: text(r.user_id),
      session_id: text(r.session_id),
      invocation_id: text(r.invocation_id),
      trace_id: text(r.trace_id),
      span_id: text(r.span_id),
      status: (text(r.status) || 'OK').toUpperCase(),
      error_message: text(r.error_message),
      is_truncated: r.is_truncated === true || r.is_truncated === 'true',
      total_ms: toNumber(first(r.total_ms, latency.total_ms)),
      ttft_ms: toNumber(first(r.ttft_ms, latency.time_to_first_token_ms)),
      prompt_tokens: toNumber(first(r.prompt_tokens, usage.prompt_token_count,
          usage.prompt_tokens, contentUsage.prompt)),
      cached_tokens: toNumber(first(r.cached_tokens,
          usage.cached_content_token_count, usage.cached_tokens,
          contentUsage.cached_tokens,
          (contentUsage.prompt_tokens_details || {}).cached_tokens)),
      candidates_tokens: toNumber(first(r.candidates_tokens,
          usage.candidates_token_count, usage.completion_tokens,
          contentUsage.completion)),
      thoughts_tokens: toNumber(first(r.thoughts_tokens,
          usage.thoughts_token_count)),
      total_tokens: toNumber(first(r.total_tokens, usage.total_token_count,
          usage.total_tokens, contentUsage.total)),
    };
  }

  function parseImport(raw) {
    const text = raw.replace(/^\uFEFF/, '').trim();
    if (!text) throw new Error('Paste rows or choose a file first.');
    let records;
    const lines = text.split(/\r?\n/).filter((l) => l.trim());
    const csvHeader = /^"?[A-Za-z_][\w ]*"?(,"?[A-Za-z_][\w ]*"?)+$/
                          .test(lines[0].trim());
    const objectLines = lines.filter((l) => l.trim().startsWith('{')).length;
    if (text.startsWith('[')) {
      records = JSON.parse(text);
    } else if (!csvHeader && objectLines * 2 >= lines.length) {
      records = text.split(/\r?\n/).filter((l) => l.trim()).map((l) => {
        try {
          return JSON.parse(l);
        } catch (e) {
          return null;
        }
      });
    } else {
      const table = parseCsv(text);
      const header = (table.shift() || []).map((h) => h.trim());
      const ownExport = header[header.length - 1] === GUARD_COLUMN;
      records = table.map((cells) => {
        const marker = cells[header.length - 1];
        const rules = ownExport && Object.hasOwn(GUARD_RULES, marker) ?
            GUARD_RULES[marker] : null;
        return Object.fromEntries(header.map((h, i) => [h, rules ?
            unguardText(cells[i] ?? '', rules) : (cells[i] ?? '')]));
      });
    }
    if (!Array.isArray(records) || !records.length) throw new Error('No rows found.');
    const rows = records.map((r, i) => {
      try {
        return normalizeRow(r, i);
      } catch (e) {
        return null;
      }
    }).filter(Boolean);
    if (!rows.length) {
      throw new Error('No row has a parseable timestamp column.');
    }
    rows.sort((a, b) => tsKey(b) - tsKey(a));
    return {rows, skipped: records.length - rows.length};
  }

  // ---------------------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------------------
  function switchView(view) {
    state.activeView = view;
    for (const name of ['report', 'table', 'model']) {
      document.getElementById(`view-${name}`).classList.toggle('hidden', name !== view);
    }
    document.querySelectorAll('.rail-btn[data-view]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.view === view);
    });
    if (view === 'table') renderExplorer();
  }

  function download(name, type, content) {
    const url = URL.createObjectURL(new Blob([content], {type}));
    const a = document.createElement('a');
    a.href = url;
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  function refreshSql() {
    const input = document.getElementById('tableIdInput');
    const error = document.getElementById('tableIdError');
    const parts = parseTableId(input.value);
    if (!parts) {
      error.textContent = 'Use project.dataset.table, for example ' +
          'my-project.my_dataset.agent_events.';
      document.getElementById('sqlModalCode').textContent = '';
      document.getElementById('btnCopySql').disabled = true;
      return;
    }
    error.textContent = '';
    document.getElementById('btnCopySql').disabled = false;
    state.tableId = parts.join('.');
    document.getElementById('sqlModalCode').textContent =
        generatePageSql(activePage(), parts);
  }

  const $ = (id) => document.getElementById(id);

  document.querySelectorAll('.rail-btn[data-view]').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });
  $('btnTheme').addEventListener('click', () => {
    currentTheme = currentTheme === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', currentTheme);
  });
  $('slicerDate').addEventListener('change', (e) => {
    state.slicers.days = Number(e.target.value);
    renderAll();
  });
  $('slicerAgent').addEventListener('change', (e) => {
    state.slicers.agent = e.target.value;
    renderAll();
  });
  $('slicerModel').addEventListener('change', (e) => {
    state.slicers.model = e.target.value;
    renderAll();
  });
  $('btnClearFilters').addEventListener('click', () => {
    state.crossFilters = {};
    renderAll();
  });
  $('btnResetPage').addEventListener('click', () => {
    state.crossFilters = {};
    state.slicers = {days: 30, agent: 'ALL', model: 'ALL'};
    $('slicerDate').value = '30';
    refreshSlicerOptions();
    renderAll();
  });
  $('btnDuplicatePage').addEventListener('click', () => {
    const copy = JSON.parse(JSON.stringify(activePage()));
    copy.id = newId('page');
    copy.visuals.forEach((v) => {
      v.id = newId('v');
    });
    copy.title += ' (copy)';
    state.pages.push(copy);
    state.activePageId = copy.id;
    renderAll();
  });
  $('btnToggleCopilot').addEventListener('click', () => {
    $('copilotPane').classList.toggle('hidden');
  });
  $('btnAddBlankPromptPage').addEventListener('click', () => {
    state.copilotMode = 'new';
    $('modeNewPage').classList.add('active');
    $('modeModifyPage').classList.remove('active');
    $('copilotPane').classList.remove('hidden');
    $('promptInput').focus();
  });
  $('modeNewPage').addEventListener('click', () => {
    state.copilotMode = 'new';
    $('modeNewPage').classList.add('active');
    $('modeModifyPage').classList.remove('active');
  });
  $('modeModifyPage').addEventListener('click', () => {
    state.copilotMode = 'modify';
    $('modeModifyPage').classList.add('active');
    $('modeNewPage').classList.remove('active');
  });
  $('promptForm').addEventListener('submit', (e) => {
    e.preventDefault();
    const value = $('promptInput').value;
    $('promptInput').value = '';
    handlePrompt(value);
  });
  $('promptInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('promptForm').requestSubmit();
    }
  });
  $('btnClearChat').addEventListener('click', () => {
    $('chatMessages').innerHTML = '';
  });

  $('btnShowSql').addEventListener('click', () => {
    $('tableIdInput').value = state.tableId;
    refreshSql();
    openModal('sqlModal', $('btnShowSql'), 'tableIdInput');
  });
  $('tableIdInput').addEventListener('input', refreshSql);
  $('btnCloseSql').addEventListener('click', () => closeModal('sqlModal'));
  $('btnCopySql').addEventListener('click', async () => {
    const code = $('sqlModalCode');
    if ($('btnCopySql').disabled || !code.textContent) return;
    let copied = false;
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(code.textContent);
        copied = true;
      } catch (err) {
        copied = false;
      }
    }
    if (!copied) {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      try {
        copied = document.execCommand('copy');
      } catch (err) {
        copied = false;
      }
    }
    $('btnCopySql').textContent = copied ? 'Copied' : 'Selected: press Ctrl+C';
    setTimeout(() => {
      $('btnCopySql').textContent = 'Copy SQL';
    }, copied ? 1200 : 4000);
  });

  $('btnImport').addEventListener('click',
      () => openModal('importModal', $('btnImport'), 'importText'));
  $('btnCloseImport').addEventListener('click', () => closeModal('importModal'));
  $('importFile').addEventListener('change', (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      $('importText').value = reader.result;
    };
    reader.readAsText(file);
  });
  $('btnApplyImport').addEventListener('click', () => {
    const status = $('importStatus');
    try {
      const {rows, skipped} = parseImport($('importText').value);
      state.rows = rows;
      state.crossFilters = {};
      refreshSlicerOptions();
      $('dataSourceBadge').textContent = `agent_events (imported, ${rows.length} rows)`;
      status.style.color = 'var(--success)';
      status.textContent = `Loaded ${rows.length} rows` +
          (skipped ? `; skipped ${skipped} without a parseable timestamp.` : '.');
      renderAll();
    } catch (err) {
      status.style.color = 'var(--error)';
      status.textContent = `Could not import: ${err.message}`;
    }
  });
  $('btnResetSample').addEventListener('click', () => {
    state.rows = SAMPLE_ROWS;
    state.crossFilters = {};
    refreshSlicerOptions();
    $('dataSourceBadge').textContent = SAMPLE_LABEL;
    $('importStatus').style.color = 'var(--muted-foreground)';
    $('importStatus').textContent = 'Restored the synthetic sample.';
    renderAll();
  });
  $('btnCloseFocus').addEventListener('click', () => closeModal('focusModal'));
  // Escape closes whichever dialog is open.
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    for (const id of ['sqlModal', 'importModal', 'focusModal']) {
      if (!$(id).classList.contains('hidden')) closeModal(id);
    }
  });

  $('tableSearch').addEventListener('input', renderExplorer);
  $('btnExportCsv').addEventListener('click', () => {
    const rows = explorerRows();
    if (!rows.length) return;
    const csv = [
      [...EXPORT_COLUMNS, GUARD_COLUMN].join(','),
      ...rows.map((r) =>
          [...EXPORT_COLUMNS.map((c) => csvCell(r[c])), GUARD_VERSION].join(',')),
    ].join('\r\n');
    download('agent_events_export.csv', 'text/csv', csv);
  });
  $('btnExportSpec').addEventListener('click', () => {
    download('looker_studio_copilot_report.json', 'application/json', JSON.stringify(
        {pages: state.pages, slicers: state.slicers, crossFilters: state.crossFilters},
        null, 2));
  });

  const chips = $('promptChips');
  chips.innerHTML = STARTER_PROMPTS.map((p, i) =>
      `<button type="button" class="chip-btn" data-chip="${i}">${escHtml(p.label)}</button>`)
      .join('');
  chips.querySelectorAll('[data-chip]').forEach((btn) => {
    btn.addEventListener('click', () => handlePrompt(STARTER_PROMPTS[Number(btn.dataset.chip)].prompt));
  });

  refreshSlicerOptions();
  renderSchema();
  appendChatMessage('agent', 'Describe the Looker Studio page you want, for example ' +
      '<i>"p95 LLM latency by model for the last 7 days"</i> or <i>"which tools ' +
      'fail most"</i>. Prompts map to the 8 Looker Studio report themes or custom ' +
      'metric-by-dimension layouts in this browser tab; nothing is sent to a server. ' +
      'Use <b>Import data</b> to load your own <code class="mono">agent_events</code> rows.');
  renderAll();
})();
