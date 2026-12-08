// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Headless smoke test for dashboards/looker_studio/copilot/app.js.
//
// Usage: node tests/looker_studio_copilot_smoke.js dashboards/looker_studio/copilot/app.js
//
// Boots the app against a minimal DOM stub built from the element ids in
// index.html, then drives it through all 8 Looker Studio page prompts, custom
// prompts, SQL generation, import, CSV export, and cross-filtering.
'use strict';

// Zone-less UTC timestamps must not shift with the browser's time zone, so run
// in a zone west of UTC where a late-evening event would move to the next day.
process.env.TZ = 'America/Los_Angeles';

const fs = require('fs');
const path = require('path');

const appPath = path.resolve(process.argv[2]);
const html = fs.readFileSync(path.join(path.dirname(appPath), 'index.html'), 'utf8');
const ids = [...html.matchAll(/id="([^"]+)"/g)].map((m) => m[1]);

class StubElement {
  constructor(id) {
    this.id = id;
    this.innerHTML = '';
    this.textContent = '';
    this.value = '';
    this.style = {};
    this.dataset = {};
    this.listeners = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
    const classes = new Set();
    this.classList = {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => ((on === undefined ? !classes.has(c) : on) ?
                              classes.add(c) :
                              classes.delete(c)),
    };
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  fire(type, extra) {
    const event = Object.assign({preventDefault() {}, target: this}, extra || {});
    (this.listeners[type] || []).forEach((fn) => fn(event));
  }
  querySelector(selector) {
    this.queried = this.queried || {};
    if (!this.queried[selector]) {
      this.queried[selector] = new StubElement();
      created.push(this.queried[selector]);
    }
    return this.queried[selector];
  }
  querySelectorAll(selector) {
    const m = selector.match(/^(\w+)?((?:\.[\w-]+|\[[\w-]+\])*)(?::not\(\.([\w-]+)\))?$/);
    if (!m) return [];
    const [, tag, rest, notClass] = m;
    const classes = [...(rest || '').matchAll(/\.([\w-]+)/g)].map((x) => x[1]);
    const attrs = [...(rest || '').matchAll(/\[([\w-]+)\]/g)].map((x) => x[1]);
    const found = [];
    for (const t of this.innerHTML.matchAll(/<(\w+)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*\/?>/g)) {
      const attrMap = Object.fromEntries([...t[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)]
          .map((a) => [a[1], a[2] ?? '']));
      const cls = (attrMap.class || '').split(/\s+/);
      if (tag && t[1] !== tag) continue;
      if (!classes.every((c) => cls.includes(c))) continue;
      if (!attrs.every((a) => a in attrMap)) continue;
      if (notClass && cls.includes(notClass)) continue;
      const el = new StubElement();
      for (const [k, v] of Object.entries(attrMap)) {
        if (k.startsWith('data-')) {
          el.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] =
              v.replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
                  .replace(/&#39;/g, '\'').replace(/&amp;/g, '&');
        }
      }
      found.push(el);
    }
    this.matched = (this.matched || []).concat(found);
    return found;
  }
  appendChild(child) {
    return child;
  }
  getBoundingClientRect() {
    return {width: 10, height: 10};
  }
  requestSubmit() {
    this.fire('submit');
  }
  focus() {
    focusedEl = this;
  }
  click() {}
}

const created = [];
let focusedEl = null;
const els = Object.fromEntries(ids.map((id) => [id, new StubElement(id)]));
// Elements start with the classes the markup gives them (dialogs start
// hidden), as in a browser.
for (const m of html.matchAll(/<\w+\s[^>]*\bid="([^"]+)"[^>]*>/g)) {
  const cls = m[0].match(/\bclass="([^"]*)"/);
  if (cls && els[m[1]]) cls[1].split(/\s+/).filter(Boolean).forEach((c) => els[m[1]].classList.add(c));
}
els.slicerDate.value = '30';
const missing = new Set();
const downloads = [];

const docListeners = {};
global.document = {
  documentElement: {setAttribute() {}},
  addEventListener(type, fn) {
    (docListeners[type] = docListeners[type] || []).push(fn);
  },
  getElementById(id) {
    if (!els[id]) {
      missing.add(id);
      els[id] = new StubElement(id);
    }
    return els[id];
  },
  querySelectorAll: () => [],
  createElement: () => {
    const el = new StubElement();
    created.push(el);
    return el;
  },
};
global.window = {matchMedia: () => ({matches: false}), innerWidth: 1280, innerHeight: 800};
global.Blob = class {
  constructor(parts) {
    downloads.push(parts.join(''));
  }
};
Object.assign(URL, {createObjectURL: () => 'blob:stub', revokeObjectURL() {}});

require(appPath);

const failures = [];
const check = (ok, message) => {
  if (!ok) failures.push(message);
};

check(missing.size === 0, `app.js reads missing element ids: ${[...missing].join(', ')}`);
check(/kpi-card/.test(els.kpiGrid.innerHTML), 'the default page renders scorecards');
check(els.pageTitle.textContent === 'Token Consumption', 'default page title');

const prompts = [
  ['Token consumption and cache hit rate by agent', 'Token Consumption'],
  ['Agent and sessions overview with traces for the last 7 days', 'Agent & Sessions'],
  ['Tool usage: tool calls by agent and the tool mix', 'Tool Usage'],
  ['LLM interactions and model usage over time', 'LLM Interactions'],
  ['User analytics: top users by sessions and events', 'User Analytics'],
  ['Show p95 LLM latency and time to first token by model', 'Latency'],
  ['Which tools fail most, with recent error messages', 'Errors'],
  ['Open trace inspector for recent events', 'Trace Inspector'],
  ['Compare events by event type as a pie', 'Total Events by Event type'],
];
for (const [prompt, title] of prompts) {
  els.promptInput.value = prompt;
  els.promptForm.fire('submit');
  check(els.pageTitle.textContent === title,
      `"${prompt}" built "${els.pageTitle.textContent}", want "${title}"`);
  check(!/NaN|undefined/.test(els.kpiGrid.innerHTML + els.smartNarrative.innerHTML),
      `"${prompt}" renders NaN or undefined`);
}
check(els.slicerDate.value === '7', '"last 7 days" sets the date control');

// Trace Inspector SQL lists events ordered by timestamp DESC.
els.promptInput.value = 'Open trace inspector for recent events';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
const traceSql = els.sqlModalCode.textContent;
check(traceSql.includes('SELECT timestamp, event_type, agent, user_id, trace_id'),
    'Trace Inspector SQL selects trace and span columns');
check(traceSql.includes('CREATE TEMP TABLE events AS'), 'SQL creates the temp table');
check(traceSql.includes('FROM `your-project.your_dataset.agent_events`'), 'SQL reads the table');
check(traceSql.includes('INTERVAL 7 DAY'), 'SQL uses the selected window');
check(traceSql.includes('DECLARE window_end DATE'),
    'SQL anchors the window on the newest day with data, like the page');
check(/GROUP BY period/.test(traceSql), 'Scorecard SQL returns the previous window too');

els.tableIdInput.value = 'bad`; DROP TABLE x; --.a.b';
els.tableIdInput.fire('input');
check(els.tableIdError.textContent !== '', 'an invalid table id shows an error');
check(els.sqlModalCode.textContent === '' && els.btnCopySql.disabled === true,
    'an invalid table id clears the SQL and disables Copy SQL');

const quotedAgent = 'o\'brien\\agent';
els.importText.value = JSON.stringify([
  {
    timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: quotedAgent,
    session_id: 's1', user_id: 'u1',
    latency_ms: {total_ms: 1200, time_to_first_token_ms: 300},
    attributes: {model: 'm1', usage_metadata: {prompt_token_count: 100,
      cached_content_token_count: 40, total_token_count: 150}},
  },
  {
    timestamp: '1784196000', event_type: 'TOOL_ERROR',
    agent: '<img src=x onerror=alert(1)>', session_id: 's2', user_id: 'u2',
    content: '{"tool":"run_query"}', latency_ms: '{"total_ms": 900}',
    status: 'ERROR', error_message: 'boom, "quoted"',
  },
  {event_type: 'LLM_RESPONSE'},
]);
els.btnApplyImport.fire('click');
check(/Loaded 2 rows; skipped 1/.test(els.importStatus.textContent),
    `import status: ${els.importStatus.textContent}`);
check(!els.slicerAgent.innerHTML.includes('<img'), 'agent names are escaped in the control');

els.slicerAgent.fire('change', {target: {value: quotedAgent}});
els.tableIdInput.value = 'my-project.my_dataset.agent_events';
els.btnShowSql.fire('click');
check(els.sqlModalCode.textContent.includes('agent = \'o\\\'brien\\\\agent\''),
    'agent names are escaped as SQL string literals');

els.slicerAgent.fire('change', {target: {value: 'ALL'}});
els.btnExportCsv.fire('click');
const csv = downloads[downloads.length - 1];
check(csv.includes('"boom, ""quoted"""'), 'CSV export quotes fields per RFC 4180');
els.importText.value = csv;
els.btnApplyImport.fire('click');
check(/Loaded 2 rows\./.test(els.importStatus.textContent),
    `CSV export re-imports: ${els.importStatus.textContent}`);

const csvRows = (text) => {
  const [header, ...lines] = text.split('\r\n');
  const cols = header.split(',');
  return lines.map((l) => Object.fromEntries(l.split(',').map((v, i) => [cols[i], v])));
};

// Formula-leading text is neutralized on export and restored on re-import.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16 23:30:00', event_type: 'TOOL_ERROR', agent: '@SUM(A1)',
    status: 'ERROR', error_message: '=HYPERLINK("http://x.test","y")'},
  {timestamp: '2026-07-16 22:00:00 UTC', event_type: 'LLM_RESPONSE', agent: 'a2',
    error_message: '\t=cmd', attributes: {usage_metadata: {total_tokens: 77}}},
  {timestamp: '2026-07-15T08:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a3',
    content: {usage: {total: 55}}},
]);
els.btnApplyImport.fire('click');
check(/Loaded 3 rows\./.test(els.importStatus.textContent),
    `formula rows import: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
const guarded = downloads[downloads.length - 1];
check(guarded.includes('\'@SUM(A1)'), 'an @-leading cell is prefixed on export');
check(guarded.includes('"\'=HYPERLINK(""http://x.test"",""y"")"'),
    'an =-leading cell is prefixed before quoting');
check(guarded.includes('\t\'=cmd') && !guarded.includes('\'\t=cmd'),
    'a tab-leading formula is guarded after the tab, where a split would start');
check(!/(^|,)[=@+\-]/m.test(guarded.replace(/"[^"]*"/g, '')),
    'no exported cell starts with a formula character');

const exported = csvRows(guarded);
check(exported.some((r) => r.timestamp === '2026-07-16T23:30:00.000Z' &&
    r.event_date === '2026-07-16'), 'a zone-less timestamp is read as UTC');
check(exported.some((r) => r.timestamp === '2026-07-16T22:00:00.000Z'),
    'a "UTC"-suffixed timestamp is read as UTC');
check(exported.some((r) => r.agent === 'a2' && r.total_tokens === '77'),
    'usage_metadata.total_tokens is read');
check(exported.some((r) => r.agent === 'a3' && r.total_tokens === '55'),
    'content.usage.total is read');

els.importText.value = guarded;
els.btnApplyImport.fire('click');
check(/Loaded 3 rows\./.test(els.importStatus.textContent),
    `guarded CSV re-imports: ${els.importStatus.textContent}`);
check(els.slicerAgent.innerHTML.includes('@SUM(A1)') &&
    !els.slicerAgent.innerHTML.includes('\'@SUM'),
    'the formula guard is removed on re-import');

// Export honours the explorer search box.
els.tableSearch.value = 'a3';
els.btnExportCsv.fire('click');
const searched = csvRows(downloads[downloads.length - 1]);
check(searched.length === 1 && searched[0].agent === 'a3',
    `export follows the explorer search: ${searched.length} rows`);
els.tableSearch.value = '';

// A malformed JSON Lines row is skipped and counted, not fatal.
els.importText.value = [
  JSON.stringify({timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE'}),
  '{not json',
].join('\n');
els.btnApplyImport.fire('click');
check(/Loaded 1 rows; skipped 1/.test(els.importStatus.textContent),
    `malformed line import: ${els.importStatus.textContent}`);

// Nearest-rank P95: nineteen 1 ms calls and one 1,000 ms call give 1 ms.
els.importText.value = JSON.stringify(Array.from({length: 20}, (_, i) => ({
  timestamp: `2026-07-16T10:00:${String(i).padStart(2, '0')}Z`,
  event_type: 'LLM_RESPONSE', agent: 'p', latency_ms: {total_ms: i === 19 ? 1000 : 1},
})));
els.btnApplyImport.fire('click');
els.promptInput.value = 'Show p95 LLM latency and time to first token by model';
els.promptForm.fire('submit');
check(/>1 ms</.test(els.kpiGrid.innerHTML) && !/1,000 ms</.test(els.kpiGrid.innerHTML),
    'P95 uses the nearest rank');

// The donut SQL folds the tail into "Other", like the chart.
els.promptInput.value = 'Compare events by event type as a pie';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(els.sqlModalCode.textContent.includes('CONCAT(\'Other (\''),
    'donut SQL folds the tail into Other');

// Charts escape labels, and clicking a bar cross-filters the page.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'TOOL_COMPLETED',
    agent: '<img src=x onerror=alert(1)>', status: 'ERROR', error_message: 'bad',
    content: {tool: 't1'}, latency_ms: {total_ms: 10}},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'TOOL_COMPLETED', agent: 'ok',
    status: 'OK', content: {tool: 't1'}, latency_ms: {total_ms: 20}},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Which tools fail most, with recent error messages';
els.promptForm.fire('submit');
check(!created.some((e) => /<img/i.test(e.innerHTML)),
    'chart labels are HTML-escaped');
check(/50\.0%/.test(els.kpiGrid.innerHTML),
    `a TOOL_COMPLETED call with status ERROR counts as an error: ${
        (els.kpiGrid.innerHTML.match(/[\d.]+%/) || [])[0]}`);
check(created.some((e) => /bad/.test(e.innerHTML) && /Recent|Error/.test(e.innerHTML) ||
    /<td[^>]*>bad<\/td>/.test(e.innerHTML)), 'the errored call is in Recent errors');
const clickables = created.flatMap((e) => e.matched || [])
    .filter((e) => e.dataset.idx !== undefined && (e.listeners.click || []).length);
check(clickables.length > 0, 'chart members get click handlers');
let filtered = false;
for (const el of clickables) {
  el.fire('click');
  if (/filter-pill/.test(els.filterPills.innerHTML)) {
    filtered = true;
    break;
  }
}
check(filtered, 'clicking a chart member cross-filters');
els.btnClearFilters.fire('click');

// Missing trace IDs and token fields stay missing, as in the SQL.
els.importText.value = JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', invocation_id: 'inv-1', agent: 'a'}]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Token usage and cache hit rate by agent';
els.promptForm.fire('submit');
check(!/>0</.test(els.kpiGrid.innerHTML) && /--/.test(els.kpiGrid.innerHTML),
    'missing token fields show -- rather than 0');
els.btnExportCsv.fire('click');
check(csvRows(downloads[downloads.length - 1])[0].trace_id === '',
    'a missing trace id does not fall back to the invocation id');

// Prompt parsing: metric before "by", dimension after; "new page" adds one.
els.modeModifyPage.fire('click');
els.promptInput.value = 'add tool calls by agent';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/SELECT\n  agent,\n  COUNTIF\(event_type IN \('TOOL_COMPLETED'/.test(els.sqlModalCode.textContent),
    '"add tool calls by agent" counts tool calls by agent');
els.promptInput.value = 'add events by user';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/SELECT\n  user_id,\n  COUNT\(\*\) AS events/.test(els.sqlModalCode.textContent),
    '"add events by user" counts events by user');
els.btnAddBlankPromptPage.fire('click');
check(els.modeNewPage.classList.contains('active') &&
    !els.modeModifyPage.classList.contains('active'),
    '"+ Add page via prompt" switches to new-page mode');
els.modeModifyPage.fire('click');
els.promptInput.value = 'Make a new page with a bar chart of llm calls by model';
els.promptForm.fire('submit');
check(els.pageTitle.textContent === 'LLM Calls by Model',
    `"make a new page ..." adds a page: ${els.pageTitle.textContent}`);
els.modeNewPage.fire('click');

// Tables: switch to table and back; a table visual shows its own metric.
els.promptInput.value = 'switch to table';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/GROUP BY model/.test(els.sqlModalCode.textContent),
    'a chart switched to a table keeps its metric and dimension');
els.promptInput.value = 'switch to bar chart';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/GROUP BY model\nHAVING llm_calls IS NOT NULL\nORDER BY llm_calls DESC, model\nLIMIT 8;/
    .test(els.sqlModalCode.textContent), 'a table switches back to a bar chart');

// SQL: anchor fallback, null measures, date top-N, row-list latency.
const pageSql = els.sqlModalCode.textContent;
check(/IF window_end IS NULL THEN/.test(pageSql),
    'the window anchor falls back when the table has no recent data');
check(/HAVING llm_calls IS NOT NULL/.test(pageSql), 'groups with no value are dropped');
els.promptInput.value = 'Show p95 LLM latency and time to first token by model';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/total_ms IS NOT NULL\nORDER BY total_ms DESC/.test(els.sqlModalCode.textContent),
    'the slowest-calls SQL skips calls with no latency');
els.promptInput.value = 'switch to bar';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/ORDER BY event_date DESC\nLIMIT 8\n\)\nORDER BY event_date;/.test(
    els.sqlModalCode.textContent), 'a per-day bar chart queries the newest 8 days');

// Agent named "agent" + failed calls only + cached tokens + UTC days + line cap.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'agent'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'other'},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'LLM calls by agent';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(!/agent = 'agent'/.test(els.sqlModalCode.textContent),
    '"by agent" does not filter to an agent named agent');
els.promptInput.value = 'LLM calls for "agent"';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/agent = 'agent'/.test(els.sqlModalCode.textContent),
    'a quoted member name still filters');
els.btnResetPage.fire('click');

const kpiSql = (sqlText) => (sqlText.split(';').find((st) => /AS period/.test(st)) || '');

els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_ERROR', agent: 'a'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'TOOL_ERROR', agent: 'a',
    content: {tool: 't'}},
  {timestamp: '2026-07-16T10:02:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    status: 'OK'},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Which tools fail most, failed calls only';
els.promptForm.fire('submit');
check(/100\.0%/.test(els.kpiGrid.innerHTML),
    `failed calls only keeps status-less failures: ${
        (els.kpiGrid.innerHTML.match(/[\d.]+%|--/) || [])[0]}`);
els.btnShowSql.fire('click');
check(/WHERE[\s\S]*event_type IN \('LLM_ERROR', 'TOOL_ERROR'\) OR/.test(
    kpiSql(els.sqlModalCode.textContent)), 'failed calls only uses the failed-call rule in SQL');
els.btnResetPage.fire('click');

els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    content: {usage: {prompt: 100, cached_tokens: 80, total: 120}}},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    attributes: {usage_metadata: {prompt_token_count: 100,
      cached_content_token_count: 0, total_token_count: 120}}},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Token usage and cache hit rate by agent';
els.promptForm.fire('submit');
check(/>40\.0%</.test(els.kpiGrid.innerHTML), 'content.usage.cached_tokens counts (80 + 0 of 200 = 40%)');
els.btnShowSql.fire('click');
check(/\$\.usage\.cached_tokens/.test(els.sqlModalCode.textContent),
    'SQL reads content.usage.cached_tokens');

const fuSql = els.sqlModalCode.textContent;
check(/INFORMATION_SCHEMA\.COLUMNS/.test(fuSql) && /EXECUTE IMMEDIATE/.test(fuSql) &&
    /IF\('attributes' IN UNNEST\(present\), 'attributes',/.test(fuSql),
    'the temp table only reads payload columns that exist');
check(!/\bDATE\(timestamp\)/.test(fuSql) && /DATE\(timestamp, 'UTC'\)/.test(fuSql) &&
    /INTERVAL 1 DAY\), 'UTC'\)/.test(fuSql), 'SQL day boundaries are UTC');

els.importText.value = JSON.stringify(Array.from({length: 15}, (_, i) => ({
  timestamp: `2026-07-16T10:${String(i).padStart(2, '0')}:00Z`,
  event_type: 'LLM_RESPONSE', agent: 'a', session_id: `s${i}`, user_id: `u${i}`})));
els.btnApplyImport.fire('click');
els.promptInput.value = 'Sessions by user';
els.promptForm.fire('submit');
els.promptInput.value = 'switch to line';
els.promptForm.fire('submit');
const userLines = created.map((e) => e.innerHTML)
    .filter((h) => /<polyline/.test(h) && />u\d+<\/text>/.test(h));
check(userLines.length > 0 && userLines.every(
    (h) => (h.match(/<circle[^>]*data-idx=/g) || []).length === 10),
    'a categorical line plots its top 10 members');
els.btnShowSql.fire('click');
check(/GROUP BY user_id\nHAVING sessions IS NOT NULL\nORDER BY sessions DESC, user_id\nLIMIT 10;/
    .test(els.sqlModalCode.textContent), 'a categorical line SQL has LIMIT 10');

// Covered vs uncovered previous window deltas.
els.importText.value = JSON.stringify(Array.from({length: 12}, (_, i) => ({
  timestamp: `2026-07-${String(5 + i).padStart(2, '0')}T10:00:00Z`,
  event_type: 'LLM_RESPONSE', agent: 'a', session_id: `s${i}`})));
els.btnApplyImport.fire('click');
els.slicerDate.fire('change', {target: {value: '7'}});
els.promptInput.value = 'Overview of sessions and users';
els.promptForm.fire('submit');
check(!/[+-]\d+(\.\d+)?(%| pts)/.test(
    els.kpiGrid.innerHTML.replace(/class="kpi-value[\s\S]*?<\/div>/g, '')),
    'deltas need a fully covered previous window');

// The data reaches back one day before the previous window (07-02), so the
// previous window counts as covered.
els.importText.value = JSON.stringify(Array.from({length: 15}, (_, i) => ({
  timestamp: `2026-07-${String(2 + i).padStart(2, '0')}T10:00:00Z`,
  event_type: i % 2 ? 'LLM_RESPONSE' : 'LLM_ERROR', agent: 'a',
  session_id: `s${i < 8 ? 0 : i}`})));
els.btnApplyImport.fire('click');
els.slicerDate.fire('change', {target: {value: '7'}});
els.promptInput.value = 'Overview of sessions and users';
els.promptForm.fire('submit');
const deltaRe = /[+-]\d+(\.\d+)?(%| pts)/;
check(deltaRe.test(els.kpiGrid.innerHTML.replace(/class="kpi-value[\s\S]*?<\/div>/g, '')),
    'a covered previous window shows a signed delta');

// Versioned formula guard (v1, v3, unknown version).
const parseCsvRows = (text) => {
  const rows = [];
  let row = [];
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
      row.push(field);
      field = '';
    } else if (c === '\r' && text[i + 1] === '\n') {
      row.push(field);
      rows.push(row);
      row = [];
      field = '';
      i++;
    } else {
      field += c;
    }
  }
  if (field || row.length) {
    row.push(field);
    rows.push(row);
  }
  const [header, ...body] = rows;
  return body.map((r) => Object.fromEntries(header.map((h, i) => [h, r[i]])));
};
const importRows = (csvText) => {
  els.importText.value = csvText;
  els.btnApplyImport.fire('click');
  return els.importStatus.textContent;
};
const searchCount = (query) => {
  const before = downloads.length;
  els.tableSearch.value = query;
  els.btnExportCsv.fire('click');
  els.tableSearch.value = '';
  return downloads.length === before ? 0 :
      parseCsvRows(downloads[downloads.length - 1]).length;
};

const V1_EXPORT = "timestamp,event_date,event_type,agent,model,tool,user_id,session_id,invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,copilot_formula_guard\r\n2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,x;'=1+1,,,u1,,,,row-1,OK,''@literal,false,,,,,,,,v1\r\n2026-07-16T10:00:00.000Z,2026-07-16,TOOL_ERROR,a,,,'@ops,,,,row-0,ERROR,'--timeout requires a value,false,,,,,,,,v1";
check(/Loaded 2 rows\./.test(importRows(V1_EXPORT)), 'the v1 fixture imports');
check(searchCount('\'@ops') === 0 && searchCount('@ops') === 1,
    'a v1 guard apostrophe is removed on import (@ops)');
check(searchCount('\'@literal') === 1, 'a literal leading apostrophe in v1 data stays');
els.btnExportCsv.fire('click');
const v1AsV3 = parseCsvRows(downloads[downloads.length - 1]);
check(v1AsV3.find((r) => r.event_type === 'TOOL_ERROR').user_id === '\'@ops' &&
    v1AsV3.every((r) => r.copilot_formula_guard === 'v3'),
    'v1 data exports again as v3');

importRows(V1_EXPORT.replace(/,v1(?=\r\n|$)/g, ',v9'));
check(searchCount('\'@ops') === 1, 'a row with an unknown guard version is kept as written');

const shapes3 = [
  [' =1', '\' =1'], ['a; =1', 'a;\' =1'], ['x;"=1+1;', 'x;\'"=1+1;'],
  ['\u0085=1', '\'\u0085=1'], ['\nplain', '\'\nplain'],
  ['\uff1d1', '\'\uff1d1'], ['\uff0b1', '\'\uff0b1'], ['\uff0d1', '\'\uff0d1'],
  ['\uff20x', '\'\uff20x'], ['plain', 'plain'],
];
importRows(JSON.stringify(shapes3.map(([agent], i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent,
  session_id: `shape-${i}`}))));
els.btnExportCsv.fire('click');
const shapeCsv3 = downloads[downloads.length - 1];
const shapeRows = parseCsvRows(shapeCsv3);
for (const [i, [raw, guarded]] of shapes3.entries()) {
  const row = shapeRows.find((r) => r.session_id === `shape-${i}`);
  check(row && row.agent === guarded, `shape ${JSON.stringify(raw)} exports as ${
      JSON.stringify(guarded)}, got ${JSON.stringify(row && row.agent)}`);
}
check(/Loaded 10 rows\./.test(importRows(shapeCsv3)), 'all v3 shapes re-import');
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === shapeCsv3, 'v3 shapes round-trip');

// ===== Follow-ups from the #695 review =====

const STARTERS = [
  'Token consumption and cache hit rate by agent',
  'Agent and sessions overview with traces for the last 7 days',
  'Tool usage: tool calls by agent and the tool mix',
  'LLM interactions and model usage over time',
  'User analytics: top users by sessions and events',
  'Show p95 LLM latency and time to first token by model',
  'Which tools fail most, with recent error messages',
  'Open trace inspector for recent events',
];
const ask = (prompt) => {
  els.promptInput.value = prompt;
  els.promptForm.fire('submit');
};
const showSql = () => {
  els.tableIdInput.value = 'my-project.my_dataset.agent_events';
  els.btnShowSql.fire('click');
  return els.sqlModalCode.textContent;
};
// The SQL statement under a visual's "-- <title>" comment.
const visualSql = (sqlText, title) => {
  const start = sqlText.indexOf(`\n-- ${title}\n`);
  if (start < 0) return '';
  const end = sqlText.indexOf('\n\n--', start + 1);
  return sqlText.slice(start, end < 0 ? undefined : end);
};
const activeVisuals = () => {
  els.btnExportSpec.fire('click');
  const spec = JSON.parse(downloads[downloads.length - 1]);
  return spec.pages[spec.pages.length - 1].visuals;
};
// The newest card for a visual title, and its chart body.
const cardFor = (title) => [...created].reverse().find((e) =>
  /class="vis-header"/.test(e.innerHTML) && e.innerHTML.includes(`title="${title}"`));
const bodyOf = (title) => {
  const card = cardFor(title);
  return card ? card.querySelector('.vis-body').innerHTML : '';
};
const setType = (title, type) =>
  cardFor(title).querySelector('select').fire('change', {target: {value: type}});
const count = (text, re) => (text.match(re) || []).length;

els.btnResetSample.fire('click');
els.btnResetPage.fire('click');
els.modeNewPage.fire('click');

// 1. Every DECLARE comes before the first statement of the script.
const declareOrderOk = (sqlText) => {
  const lines = sqlText.split('\n');
  const firstStatement =
      lines.findIndex((l) => /^(IF|SET|EXECUTE|CREATE|SELECT|WITH)\b/.test(l));
  const declares = lines.flatMap((l, i) => (/^DECLARE\b/.test(l) ? [i] : []));
  return declares.length === 2 && firstStatement > Math.max(...declares);
};
for (const prompt of STARTERS) {
  ask(prompt);
  check(declareOrderOk(showSql()),
      `"${prompt}": every DECLARE comes before IF, SET, EXECUTE IMMEDIATE, and SELECT`);
}

// 2. Starter prompts keep categorical charts categorical; only per-day
// charts are lines, even for "over time".
for (const prompt of STARTERS) {
  ask(prompt);
  const wrong = activeVisuals().filter((v) =>
    v.dim !== 'span_id' && (v.type === 'line') !== (v.dim === 'event_date'));
  check(!wrong.length, `"${prompt}": wrong chart types ${
      JSON.stringify(wrong.map((v) => [v.title, v.type]))}`);
}
ask('LLM interactions and model usage over time');
check(activeVisuals().find((v) => v.title === 'Top 5 Agents by LLM Calls').type === 'hbar',
    '"over time" leaves Top 5 Agents by LLM Calls as a bar chart');
ask('Token consumption over time as a line chart');
check(activeVisuals().find((v) => v.title === 'Token Usage by Agent').type === 'line',
    'asking for a line chart still changes the template chart');

// 3. A per-day donut's shares add up to 100% and its total is of the slices.
ask('Token consumption and cache hit rate by agent');
setType('Token Consumption Over Time', 'donut');
const dayDonut = bodyOf('Token Consumption Over Time');
const dayShares = [...dayDonut.matchAll(/>(\d+\.\d)%</g)].map((m) => Number(m[1]));
const dayShareSum = dayShares.reduce((a, b) => a + b, 0);
check(dayShares.length === 6 && Math.abs(dayShareSum - 100) < 0.5,
    `per-day donut shares add up to 100%: ${dayShares.length} slices, ${dayShareSum.toFixed(1)}%`);

// 4. Top-N charts show N members, with the same LIMIT as the SQL.
ask('User analytics: top users by sessions and events');
const fiveUserDonut = bodyOf('Top 5 Users by Token Consumption');
check(count(fiveUserDonut, /class="donut-legend-row[" ]/g) === 5 && !/Other \(/.test(fiveUserDonut),
    `Top 5 Users by Token Consumption shows 5 users and no Other: ${
        count(fiveUserDonut, /class="donut-legend-row[" ]/g)}`);
const usersSql = showSql();
const fiveUserSql = visualSql(usersSql, 'Top 5 Users by Token Consumption');
check(/LIMIT 5;/.test(fiveUserSql) && !/Other/.test(fiveUserSql),
    'Top 5 Users by Token Consumption SQL has LIMIT 5 and no Other');
const shownUsers = [...bodyOf('Top 5 Users by Token Consumption')
    .matchAll(/<span class="truncate" title="([^"]+)"/g)].map((m) => m[1]);
check(shownUsers.length === 5, `the Top 5 Users donut lists 5 users: ${shownUsers}`);
setType('Top 5 Users by Sessions', 'donut');
const sessDonut = bodyOf('Top 5 Users by Sessions');
check(count(sessDonut, /class="donut-legend-row[" ]/g) === 5 && !/Other \(/.test(sessDonut),
    'a top-5 chart switched to a donut shows 5 members, not 4 and Other');
ask('Token consumption and cache hit rate by agent');
setType('Token Usage by Agent', 'table');
check(count(bodyOf('Token Usage by Agent'), /<tr[^>]*data-idx=/g) === 5,
    `a limit-5 chart switched to a table shows 5 rows: ${
        count(bodyOf('Token Usage by Agent'), /<tr[^>]*data-idx=/g)}`);
check(/LIMIT 5;/.test(visualSql(showSql(), 'Token Usage by Agent')),
    'the table SQL has the same LIMIT 5');
ask('Token consumption and cache hit rate by agent');
const modelDonut = bodyOf('Token Share by Model');
check(count(modelDonut, /class="donut-legend-row[" ]/g) <= 6,
    'a donut without a limit still caps its slices');

// 5. A call with no agent isn't clickable and never sets an empty filter.
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'TOOL_ERROR', agent: '',
    status: 'ERROR', error_message: 'no agent', content: {tool: 't'},
    latency_ms: {total_ms: 50}},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'named',
    latency_ms: {total_ms: 70}},
  {timestamp: '2026-07-16T10:02:00Z', event_type: 'TOOL_ERROR', agent: 'named',
    status: 'ERROR', error_message: 'named failure', content: {tool: 't'},
    latency_ms: {total_ms: 60}},
]));
for (const [prompt, title] of [
  ['Which tools fail most, with recent error messages', 'Recent Errors'],
  ['Show p95 LLM latency and time to first token by model', 'Slowest LLM and Tool Calls'],
  ['Open trace inspector for recent events', 'Event-Level Trace Inspector'],
]) {
  ask(prompt);
  const body = bodyOf(title);
  check(!/data-agent=""/.test(body) && /<tr>/.test(body),
      `${title}: a row with no agent has no click target or pointer`);
  const card = cardFor(title).querySelector('.vis-body');
  let blankPill = false;
  let blankSql = false;
  // The rows the page bound handlers to (querySelectorAll records them).
  const rows = (card.matched || []).filter((e) => e.dataset.agent !== undefined);
  check(rows.length > 0, `${title}: the row list was bound`);
  for (const tr of rows) {
    tr.fire('click');
    blankPill = blankPill ||
        /Agent:<\/span><span style="font-weight:500;"><\/span>/.test(els.filterPills.innerHTML);
    blankSql = blankSql || /agent = ''/.test(showSql());
    els.btnClearFilters.fire('click');
  }
  check(!blankPill, `${title}: clicking a row never sets an empty agent filter`);
  check(!blankSql, `${title}: SQL never filters on agent = ''`);
}

// 6. "Make a <type> chart of ..." builds a page; "make it ..." switches charts.
els.btnResetSample.fire('click');
ask('Token consumption and cache hit rate by agent');
const pagesBefore = count(els.pageTabs.innerHTML, /data-tab=/g);
ask('Make a bar chart of tool usage');
check(count(els.pageTabs.innerHTML, /data-tab=/g) === pagesBefore + 1 &&
    els.pageTitle.textContent === 'Tool Usage',
    `"make a bar chart of tool usage" builds a page: ${els.pageTitle.textContent}`);
ask('Make it a pie');
check(activeVisuals().filter((v) => v.dim !== 'span_id').every((v) => v.type === 'donut'),
    '"make it a pie" switches the charts on the page');

// 7. Ported from the Power BI preview's checks.
// SQL normalization, like the page: status, event type, empty members.
ask('Compare events by event type as a pie');
const normSql = showSql();
check(/COALESCE\(NULLIF\(UPPER\(status\), ''\), 'OK'\) AS status/.test(normSql),
    'SQL upper-cases status and treats a missing one as OK');
check(/COALESCE\(NULLIF\(event_type, ''\), 'UNKNOWN'\) AS event_type/.test(normSql),
    'SQL treats a missing event type as UNKNOWN');
check(/NULLIF\(event_type, ''\) IS NOT NULL/.test(normSql),
    'SQL drops empty dimension members');
check(/COALESCE\(NULLIF\(JSON_VALUE\(@@ATTRIBUTES@@, '\$\.model'\), ''\)/.test(normSql),
    'an empty attributes.model falls back to model_version in SQL');

// A failed LLM_RESPONSE counts in the error rate, on the page and in SQL.
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    status: 'ERROR', error_message: 'quota'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'a', status: 'OK'},
]));
ask('Which tools fail most, with recent error messages');
check(/50\.0%/.test(els.kpiGrid.innerHTML), 'an error-status LLM_RESPONSE counts as failed');
check(/<td[^>]*title="quota"/.test(bodyOf('Recent Errors')),
    'an error-status LLM_RESPONSE is listed in Recent Errors');
check(/100 \* SAFE_DIVIDE\(COUNTIF\(\(event_type IN \('LLM_ERROR', 'TOOL_ERROR'\) OR \(event_type IN \('LLM_RESPONSE', 'TOOL_COMPLETED'\) AND status = 'ERROR'\)\)\), COUNTIF\(event_type IN \('LLM_RESPONSE', 'LLM_ERROR', 'TOOL_COMPLETED', 'TOOL_ERROR'\)\)\) AS error_rate/
    .test(kpiSql(showSql())), 'the KPI error rate uses the failed-call rule');

// No cached-token telemetry is unknown; an explicit zero is a real 0%.
importRows(JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a',
  attributes: {usage_metadata: {prompt_token_count: 100, total_token_count: 120}}}]));
ask('Token usage and cache hit rate by agent');
check(!/>0\.0%</.test(els.kpiGrid.innerHTML), 'missing cache telemetry is not a 0% hit rate');
importRows(JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a', attributes: {usage_metadata: {
    prompt_token_count: 100, cached_content_token_count: 0, total_token_count: 120}}}]));
check(/>0\.0%</.test(els.kpiGrid.innerHTML), 'an explicit zero cached count is 0%');

// prompt_tokens_details.cached_tokens counts toward the hit rate.
importRows(JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a',
  content: {usage: {prompt: 100, total: 120, prompt_tokens_details: {cached_tokens: 25}}}}]));
check(/>25\.0%</.test(els.kpiGrid.innerHTML),
    'prompt_tokens_details.cached_tokens counts toward the cache hit rate');

// Microseconds keep the order of same-millisecond rows.
importRows(JSON.stringify([
  {timestamp: '2026-07-16 10:00:00.123400 UTC', event_type: 'TOOL_ERROR', agent: 'first',
    status: 'ERROR'},
  {timestamp: '2026-07-16 10:00:00.123900 UTC', event_type: 'TOOL_ERROR', agent: 'second',
    status: 'ERROR'},
]));
els.btnExportCsv.fire('click');
const usRows = parseCsvRows(downloads[downloads.length - 1]);
check(usRows.length === 2 && usRows[0].agent === 'second' &&
    usRows[0].timestamp === '2026-07-16T10:00:00.123900Z',
    `microseconds are kept for order and export: ${usRows.map((r) => r.timestamp)}`);
ask('Open trace inspector for recent events');
check(/^[\s\S]*?second[\s\S]*first/.test(bodyOf('Event-Level Trace Inspector')),
    'the Trace Inspector lists the later microsecond first');

// A damaged first JSON Lines record doesn't send the paste to the CSV parser.
const goodLine = JSON.stringify({timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE'});
check(/Loaded 2 rows; skipped 1/.test(importRows(
    ['"timestamp": "2026-07-16T10:00"}', goodLine, goodLine].join('\n'))),
    `a damaged first JSON Lines record is skipped: ${els.importStatus.textContent}`);

// Timestamps: microsecond and nanosecond epochs; out-of-range values are skipped.
check(/Loaded 3 rows; skipped 2/.test(importRows(JSON.stringify([
  {timestamp: '1784196000000000', event_type: 'LLM_RESPONSE', agent: 'us'},
  {timestamp: '1784196000000000000', event_type: 'LLM_RESPONSE', agent: 'ns'},
  {timestamp: '1.784196E9', event_type: 'LLM_RESPONSE', agent: 'exp'},
  {timestamp: '99999999999999999999', event_type: 'LLM_RESPONSE', agent: 'huge'},
  {timestamp: '+100000-01-01T00:00:00Z', event_type: 'LLM_RESPONSE', agent: 'far'},
]))), `epoch forms import: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
const epochRows = parseCsvRows(downloads[downloads.length - 1]);
check(epochRows.every((r) => r.timestamp === '2026-07-16T10:00:00.000Z' &&
    r.event_date === '2026-07-16'),
    `second, microsecond, and nanosecond epochs agree: ${
        epochRows.map((r) => `${r.agent}=${r.timestamp}`)}`);

// An empty top-level column doesn't hide a nested value.
importRows('timestamp,event_type,agent,total_ms,total_tokens,latency_ms,attributes\r\n' +
    '2026-07-16T10:00:00Z,LLM_RESPONSE,a,,,"{""total_ms"": 900}",' +
    '"{""usage_metadata"": {""total_token_count"": 42}}"\r\n');
els.btnExportCsv.fire('click');
const nested = parseCsvRows(downloads[downloads.length - 1])[0];
check(nested.total_ms === '900' && nested.total_tokens === '42',
    `empty top-level columns fall back to nested values: ${nested.total_ms}, ${nested.total_tokens}`);

// Whitespace, full-width, CR/tab, and CRLF shapes are guarded and round-trip.
const shapes2 = [' =1', 'a; =1', '\u00a0=1', '\u3000+1', '\ufeff@x', '\uff1dcmd',
  '\rplain', '\tplain', 'line1;\r\nline2'];
importRows(JSON.stringify(shapes2.map((agent, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent,
  session_id: `ws-${i}`}))));
els.btnExportCsv.fire('click');
const shapeCsv2 = downloads[downloads.length - 1];
const wsRows = parseCsvRows(shapeCsv2);
const wsWant = ['\' =1', 'a;\' =1', '\'\u00a0=1', '\'\u3000+1', '\'\ufeff@x',
  '\'\uff1dcmd', '\'\rplain', '\'\tplain', 'line1;\r\nline2'];
for (const [i, want] of wsWant.entries()) {
  const row = wsRows.find((r) => r.session_id === `ws-${i}`);
  check(row && row.agent === want, `shape ${JSON.stringify(shapes2[i])} exports as ${
      JSON.stringify(want)}, got ${JSON.stringify(row && row.agent)}`);
}
check(new RegExp(`Loaded ${shapes2.length} rows\\.`).test(importRows(shapeCsv2)),
    `all whitespace shapes re-import: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === shapeCsv2, 'whitespace shapes round-trip');

// A v2 export is decoded with the v2 rules. These values decode differently
// under v3 (which would drop the apostrophe), so reading v2 as v3 fails.
const V2_HEADER = 'timestamp,event_date,event_type,agent,model,tool,user_id,session_id,' +
    'invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,' +
    'prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,' +
    'copilot_formula_guard';
const V2_EXPORT = V2_HEADER + '\r\n' +
    '2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,"\'""=1",,,u1,,,,row-1,OK,' +
    '"\'\nplain",false,,,,,,,,v2\r\n' +
    '2026-07-16T10:00:00.000Z,2026-07-16,TOOL_ERROR,a,,,\'@ops,,,,row-0,ERROR,' +
    '\'--flag,false,,,,,,,,v2';
check(/Loaded 2 rows\./.test(importRows(V2_EXPORT)),
    `the v2 fixture imports: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
const fromV2 = downloads[downloads.length - 1];
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:01.000Z', event_type: 'LLM_RESPONSE', agent: '\'"=1',
    user_id: 'u1', span_id: 'row-1', status: 'OK', error_message: '\'\nplain'},
  {timestamp: '2026-07-16T10:00:00.000Z', event_type: 'TOOL_ERROR', agent: 'a',
    user_id: '@ops', span_id: 'row-0', status: 'ERROR', error_message: '--flag'},
]));
els.btnExportCsv.fire('click');
check(fromV2 === downloads[downloads.length - 1],
    'importing the v2 fixture restores the values it was written from');
importRows(V2_EXPORT.replace(/,v2(?=\r\n|$)/g, ',v3'));
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] !== fromV2,
    'the v2 fixture decoded with v3 rules differs, so the v2 rules are needed');

// 8. Percentiles, Trace Inspector, tool completions, and "user 0".
importRows(JSON.stringify(Array.from({length: 20}, (_, i) => ({
  timestamp: `2026-07-16T10:00:${String(i).padStart(2, '0')}Z`,
  event_type: 'LLM_RESPONSE', agent: 'p', attributes: {model: 'm'},
  latency_ms: {total_ms: (i + 1) * 10}}))));
for (const [p, want] of [[50, 100], [75, 150], [90, 180], [95, 190], [99, 200]]) {
  ask(`Show p${p} LLM latency by model`);
  check(els.kpiGrid.innerHTML.includes(`>P${p} LLM Latency (ms)<`) &&
      els.kpiGrid.innerHTML.includes(`>${want} ms<`),
      `"p${p} latency" shows a P${p} scorecard of ${want} ms`);
  check(activeVisuals().some((v) => v.metric === `p${p}_llm_latency` && v.dim === 'model'),
      `"p${p} latency" charts P${p} by model`);
  check(new RegExp(`\\[OFFSET\\(${p}\\)\\] AS p${p}_llm_latency`).test(showSql()),
      `"p${p} latency" SQL uses OFFSET(${p})`);
}

importRows(JSON.stringify(Array.from({length: 15}, (_, i) => ({
  timestamp: `2026-07-16T10:${String(i).padStart(2, '0')}:00Z`,
  event_type: 'LLM_RESPONSE', agent: `agent-${i}`, trace_id: `t${i}`,
  span_id: `s${i}`}))));
ask('Open trace inspector for recent events');
const inspector = bodyOf('Event-Level Trace Inspector');
const spans = [...inspector.matchAll(/title="(s\d+)"/g)].map((m) => m[1]);
check(spans.length === 12 && spans[0] === 's14' && spans[11] === 's3',
    `the Trace Inspector lists the newest 12 events first: ${spans}`);
check(/ORDER BY timestamp DESC\nLIMIT 12;/.test(
    visualSql(showSql(), 'Event-Level Trace Inspector')),
    'the Trace Inspector SQL orders by timestamp DESC with LIMIT 12');

importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    content: {tool: 't'}},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    content: {tool: 't'}},
  {timestamp: '2026-07-16T10:02:00Z', event_type: 'TOOL_ERROR', agent: 'a',
    status: 'ERROR', content: {tool: 't'}},
]));
ask('Tool usage: tool calls by agent and the tool mix');
check(/>2<\/span>/.test(bodyOf('Tool Completions by Agent')),
    'Tool Completions by Agent counts TOOL_COMPLETED rows only');
check(/COUNTIF\(event_type = 'TOOL_COMPLETED'\) AS tool_completions/.test(
    visualSql(showSql(), 'Tool Completions by Agent')),
    'Tool Completions by Agent SQL counts TOOL_COMPLETED only');

importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', user_id: 'alice'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', user_id: 'user-007'},
]));
ask('Show events for user 0');
check(!/alice/.test(els.filterPills.innerHTML), '"user 0" does not filter to a user with no digits');
ask('Show events for user 7');
check(/user-007/.test(els.filterPills.innerHTML), '"user 7" filters to user-007');
els.btnClearFilters.fire('click');

// Escape closes dialogs; the focus dialog follows cross-filters.
els.btnResetSample.fire('click');
ask('Token consumption and cache hit rate by agent');
check(els.focusModal.classList.contains('hidden'), 'the focus dialog starts hidden');
cardFor('Token Usage by Agent').querySelector('[data-focus]').fire('click');
check(!els.focusModal.classList.contains('hidden') && focusedEl === els.btnCloseFocus,
    'Focus opens the dialog and moves focus into it');
const focusBefore = els.focusBody.innerHTML;
const firstAgent = (focusBefore.match(/title="([^"]+)"/) || [])[1];
els.slicerAgent.fire('change', {target: {value: firstAgent}});
check(els.focusBody.innerHTML !== focusBefore,
    'the open focus dialog redraws when the filters change');
els.slicerAgent.fire('change', {target: {value: 'ALL'}});
els.btnShowSql.fire('click');
(docListeners.keydown || []).forEach((fn) => fn({key: 'Escape'}));
check(els.focusModal.classList.contains('hidden') && els.sqlModal.classList.contains('hidden'),
    'Escape closes the open dialogs');
check(/<button type="button" class="page-tab-label[^"]*" data-tab=/.test(els.pageTabs.innerHTML),
    'page tabs are buttons');

// ===== Follow-ups from issue #700 =====

// 1. LLM calls are distinct trace/span pairs, and tool invocations distinct
// invocation IDs among completed rows, as in the published report.
els.btnResetPage.fire('click');
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't1', span_id: 's1'},
  {timestamp: '2026-07-16T10:00:01Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't1', span_id: 's1'},
  {timestamp: '2026-07-16T10:00:02Z', event_type: 'LLM_RESPONSE', agent: 'a'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'inv-1', content: {tool: 't'}},
  {timestamp: '2026-07-16T10:01:01Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'inv-1', content: {tool: 't'}},
  {timestamp: '2026-07-16T10:01:02Z', event_type: 'TOOL_ERROR', agent: 'a',
    invocation_id: 'inv-1', status: 'ERROR', content: {tool: 't'}},
]));
ask('LLM interactions and model usage over time');
// The value shown on the scorecard with this label (within one card).
const kpiValue = (label) => {
  const m = els.kpiGrid.innerHTML.match(new RegExp(
      `>${label}</span>(?:(?!kpi-card)[\\s\\S])*?kpi-value tabular">([^<]*)<`));
  return m ? m[1] : null;
};
check(kpiValue('LLM Calls') === '2',
    `two rows on one span plus one span-less row are 2 LLM calls: ${kpiValue('LLM Calls')}`);
const callsSql = kpiSql(showSql());
check(/COUNT\(DISTINCT IF\(event_type = 'LLM_RESPONSE', IF\(NULLIF\(span_id, ''\) IS NULL, row_key, CONCAT\(COALESCE\(trace_id, ''\), '\|', span_id\)\), NULL\)\) AS llm_calls/
    .test(callsSql), 'LLM calls SQL counts distinct trace/span pairs');
check(/GENERATE_UUID\(\) AS row_key/.test(showSql()) && /\n  invocation_id,\n/.test(showSql()),
    'the temp table keeps invocation_id and a row key');
ask('Tool usage: tool calls by agent and the tool mix');
check(kpiValue('Tool Invocations') === '1',
    `one invocation with two completions and an error is 1 tool invocation: ${
        kpiValue('Tool Invocations')}`);
check(/COUNT\(DISTINCT IF\(event_type = 'TOOL_COMPLETED' AND NULLIF\(tool, ''\) IS NOT NULL, NULLIF\(invocation_id, ''\), NULL\)\) AS tool_invocations/
    .test(kpiSql(showSql())), 'tool invocations SQL counts distinct invocation IDs that name a tool');
for (const col of ['session_id', 'user_id', 'trace_id']) {
  const defs = els.metricDefsList.innerHTML.replace(/&#39;|&#x27;/g, '\'');
  check(new RegExp(`COUNT\\(DISTINCT NULLIF\\(${col}, ''\\)\\)`).test(defs),
      `distinct ${col} counts skip empty IDs in SQL`);
}

// 2. "by agent for model m1" groups by agent and filters to m1.
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a1',
    attributes: {model: 'm1'}, span_id: 'x1'},
  {timestamp: '2026-07-16T10:00:01Z', event_type: 'LLM_RESPONSE', agent: 'a2',
    attributes: {model: 'm2'}, span_id: 'x2'},
]));
ask('LLM calls by agent for model m1');
{
  const v = activeVisuals()[0];
  check(v.dim === 'agent' && v.metric === 'llm_calls',
      `"by agent for model m1" groups by agent: ${v.dim} / ${v.metric}`);
  check(/model = 'm1'/.test(showSql()), '"for model m1" filters to m1');
  const body = bodyOf('LLM Calls by Agent');
  check(/>a1</.test(body) && !/>a2</.test(body),
      '"for model m1" leaves only model m1\'s agent on the chart');
}
els.btnResetPage.fire('click');

// 3. Tool and first-token percentile prompts chart what they name.
importRows(JSON.stringify(Array.from({length: 20}, (_, i) => ({
  timestamp: `2026-07-16T10:00:${String(i).padStart(2, '0')}Z`,
  event_type: i % 2 ? 'TOOL_COMPLETED' : 'LLM_RESPONSE', agent: 'p',
  attributes: {model: 'm'}, content: {tool: 'tool-a'},
  latency_ms: {total_ms: (i + 1) * 10, time_to_first_token_ms: (i + 1) * 2}}))));
ask('Show p99 tool latency by tool');
check(activeVisuals().some((v) => v.metric === 'p99_tool_latency' && v.dim === 'tool'),
    '"p99 tool latency by tool" charts P99 tool latency by tool');
// The first scorecard is the one the prompt asks about (main led with P99
// LLM latency here).
check((els.kpiGrid.innerHTML.match(/class="kpi-label truncate">([^<]+)</) || [])[1] ===
    'P99 Tool Latency (ms)',
    `"p99 tool latency" leads with the P99 tool latency scorecard: ${
        (els.kpiGrid.innerHTML.match(/class="kpi-label truncate">([^<]+)</) || [])[1]}`);
ask('Show p99 time to first token by model');
check(activeVisuals().some((v) => v.metric === 'p99_ttft' && v.dim === 'model'),
    '"p99 time to first token" charts P99 time to first token by model');
check(/\[OFFSET\(99\)\] AS p99_ttft/.test(showSql()), 'P99 time to first token SQL');
ask('Show p95 LLM latency and time to first token by model');
check(activeVisuals().some((v) => v.metric === 'p95_llm_latency' && v.dim === 'model'),
    'the Latency starter still charts P95 LLM latency by model');

// 4. The previous window counts as covered only when data reaches back
// before its first day; SQL returns the same check.
importRows(JSON.stringify(Array.from({length: 14}, (_, i) => ({
  timestamp: `2026-07-${String(3 + i).padStart(2, '0')}T10:00:00Z`,
  event_type: 'LLM_RESPONSE', agent: 'a', session_id: `s${i}`, span_id: `c${i}`}))));
els.slicerDate.fire('change', {target: {value: '7'}});
ask('Overview of sessions and users');
check(!/[+-]\d+(\.\d+)?(%| pts)/.test(
    els.kpiGrid.innerHTML.replace(/class="kpi-value[\s\S]*?<\/div>/g, '')),
    'data that starts on the previous window\'s first day shows no delta');
check(/AS previous_window_covered;/.test(showSql()), 'SQL returns previous_window_covered');
// A 7-day window's previous window starts 13 days before window_end; data
// must exist before that day.
check(/WHERE timestamp < TIMESTAMP\(DATE_SUB\(window_end, INTERVAL 13 DAY\), 'UTC'\)\)\n  AS previous_window_covered;/
    .test(showSql()), 'previous_window_covered checks for data before the previous window');
els.btnResetPage.fire('click');

// 5. A missing span_id stays missing in the Trace Inspector and the export.
importRows(JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'nospan'}]));
ask('Open trace inspector for recent events');
check(!/row-0/.test(bodyOf('Event-Level Trace Inspector')),
    'the Trace Inspector shows no made-up span ID');
els.btnExportCsv.fire('click');
check(parseCsvRows(downloads[downloads.length - 1])[0].span_id === '',
    'the export keeps a missing span_id empty');

// 6/7. Keyboard: chart members and rows are focusable buttons that
// cross-filter with Enter; dialogs take and return focus.
els.btnResetSample.fire('click');
ask('Token consumption and cache hit rate by agent');
{
  const body = cardFor('Token Usage by Agent').querySelector('.vis-body');
  check(/class="chart-bar"[^>]*tabindex="0" role="button" aria-label="Filter by /
      .test(body.innerHTML), 'bars are focusable buttons');
  const bar = (body.matched || []).find((e) => e.dataset.idx !== undefined &&
      (e.listeners.keydown || []).length);
  check(bar !== undefined, 'bars handle keyboard activation');
  if (bar) {
    bar.fire('keydown', {key: 'Enter'});
    check(/filter-pill/.test(els.filterPills.innerHTML), 'Enter on a bar cross-filters');
  }
  els.btnClearFilters.fire('click');
  check(!/data-idx="\d+" tabindex/.test(bodyOf('Token Consumption Over Time')),
      'per-day points are not focusable filter buttons');
}
els.btnImport.fire('click');
check(focusedEl === els.importText, 'opening Import focuses the text box');
els.btnCloseImport.fire('click');
check(focusedEl === els.btnImport, 'closing Import returns focus to its button');
els.btnShowSql.fire('click');
check(focusedEl === els.tableIdInput, 'opening the SQL dialog focuses the table ID');
els.btnCloseSql.fire('click');
check(focusedEl === els.btnShowSql, 'closing the SQL dialog returns focus');
check(/id="importFile"[^>]*class="visually-hidden"/.test(html),
    'the file input stays reachable with the keyboard');

// Smaller: per-day points sit at their dates; nanosecond epochs keep their
// microseconds.
importRows(JSON.stringify(['2026-07-10', '2026-07-11', '2026-07-16'].map((d, i) => ({
  timestamp: `${d}T10:00:00Z`, event_type: 'LLM_RESPONSE', agent: 'a',
  span_id: `d${i}`, attributes: {usage_metadata: {total_token_count: 10}}}))));
ask('Token consumption and cache hit rate by agent');
{
  const xs = [...bodyOf('Token Consumption Over Time')
      .matchAll(/<circle cx="([\d.]+)"[^>]*data-idx=/g)].map((m) => Number(m[1]));
  const ratio = xs.length === 3 ? (xs[1] - xs[0]) / (xs[2] - xs[0]) : NaN;
  check(Math.abs(ratio - 1 / 6) < 0.01,
      `per-day points are placed by date (one day of six): ${ratio.toFixed(3)}`);
}
check(/Loaded 2 rows\./.test(importRows(JSON.stringify([
  {timestamp: '1784196000123999700', event_type: 'LLM_RESPONSE', agent: 'later'},
  {timestamp: '1784196000123900000', event_type: 'LLM_RESPONSE', agent: 'earlier'},
]))), `nanosecond epochs import: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
{
  const nsRows = parseCsvRows(downloads[downloads.length - 1]);
  check(nsRows[0].agent === 'later' && nsRows[0].timestamp === '2026-07-16T10:00:00.123999Z' &&
      nsRows[1].timestamp === '2026-07-16T10:00:00.123900Z',
      `nanosecond epochs keep order and microseconds: ${nsRows.map((r) => r.timestamp)}`);
}

// ===== Follow-ups from the #763 review =====

// Pies of a distinct count fold into "Other" too, counting the folded
// members' rows again (an invocation that used two folded tools counts
// once), with shares and a centre total like other count pies.
els.btnResetPage.fire('click');
importRows(JSON.stringify([
  ...Array.from({length: 6}, (_, i) => ({
    timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: `inv-${i + 1}`, content: {tool: `tool-${i + 1}`}})),
  {timestamp: '2026-07-16T10:00:06Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'inv-shared', content: {tool: 'tool-7'}},
  {timestamp: '2026-07-16T10:00:07Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'inv-shared', content: {tool: 'tool-8'}},
]));
ask('Tool usage: tool calls by agent and the tool mix');
{
  const pie = bodyOf('Tool Invocations');
  check(/Other \(3\)/.test(pie), `the Tool Invocations pie folds the tail into Other: ${
      (pie.match(/Other \(\d+\)/) || ['none'])[0]}`);
  // Top 5 tools have 1 invocation each; Other = tool-6 + the shared one = 2.
  // Shares are of 5 + 2 = 7; summing would give Other 3 of 8.
  check(/>28\.6%</.test(pie) && !/>37\.5%</.test(pie),
      'the Other slice counts a shared invocation once');
  check(/>7<\/text><text[^>]*>Distinct total</.test(pie),
      'the centre total is the distinct total (7)');
  const pieSql = visualSql(showSql(), 'Tool Invocations');
  check(/JOIN labeled USING \(tool\)/.test(pieSql) &&
      /COUNT\(DISTINCT IF\(event_type = 'TOOL_COMPLETED' AND NULLIF\(tool, ''\) IS NOT NULL, NULLIF\(invocation_id, ''\), NULL\)\) AS tool_invocations/
          .test(pieSql),
      'the pie SQL counts the folded label again instead of summing');
}
importRows(JSON.stringify(Array.from({length: 8}, (_, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent: 'a',
  trace_id: 't', span_id: `s${i}`, attributes: {model: `model-${i + 1}`}}))));
ask('LLM interactions and model usage over time');
{
  const pie = bodyOf('LLM Calls by Model');
  const shares = [...pie.matchAll(/>(\d+\.\d)%</g)].map((m) => Number(m[1]));
  check(/Other \(3\)/.test(pie) && Math.abs(shares.reduce((a, b) => a + b, 0) - 100) < 0.5,
      `the LLM Calls by Model pie folds into Other with shares adding up to 100%: ${shares}`);
}

// Table rows keep table semantics; the filter is a button in the cell.
els.btnResetSample.fire('click');
ask('Token consumption and cache hit rate by agent');
setType('Token Usage by Agent', 'table');
{
  const card = cardFor('Token Usage by Agent').querySelector('.vis-body');
  check(!/<tr[^>]*role="button"/.test(card.innerHTML) &&
      /<button type="button" class="cell-filter" data-idx="0"/.test(card.innerHTML),
      'table rows have a filter button instead of role="button"');
  const btn = (card.matched || []).find((e) => e.dataset.idx !== undefined &&
      (e.listeners.click || []).length && !(e.listeners.mousemove || []).length);
  check(btn !== undefined, 'the cell filter button is bound');
  if (btn) {
    let stopped = 0;
    btn.fire('click', {stopPropagation() { stopped++; }});
    check(/filter-pill/.test(els.filterPills.innerHTML), 'the cell filter button cross-filters');
    check(stopped === 1, 'the cell filter button stops the row click (no double toggle)');
  }
  els.btnClearFilters.fire('click');
  check(!(card.matched || []).some((e) => e.dataset.idx !== undefined &&
      (e.listeners.mousemove || []).length && (e.listeners.keydown || []).length),
      'table rows have no keyboard handler of their own (the cell button has it)');
}

// ===== Follow-ups from #767 =====

// "by day" groups by date (a regression on the custom-page path), but a time
// window such as "last 7 days" without "by" does not.
els.btnResetSample.fire('click');
ask('events by day over time');
check(activeVisuals()[0].dim === 'event_date',
    `"events by day over time" groups by date: ${activeVisuals()[0].dim}`);
ask('Show events in the last 7 days');
check(activeVisuals()[0].dim === 'agent',
    `"events in the last 7 days" is not grouped by date: ${activeVisuals()[0].dim}`);
els.btnResetPage.fire('click');

// Time-to-first-token percentiles match in either order, and "latency" in the
// wording doesn't turn them into LLM latency (page and added chart).
importRows(JSON.stringify(Array.from({length: 20}, (_, i) => ({
  timestamp: `2026-07-16T10:00:${String(i).padStart(2, '0')}Z`,
  event_type: 'LLM_RESPONSE', agent: 'p', span_id: `f${i}`, attributes: {model: 'm'},
  latency_ms: {total_ms: (i + 1) * 10, time_to_first_token_ms: (i + 1) * 2}}))));
ask('ttft p99 by model');
check(activeVisuals().some((v) => v.metric === 'p99_ttft' && v.dim === 'model'),
    '"ttft p99 by model" charts P99 time to first token by model');
ask('Add p99 ttft latency by model');
{
  const added = activeVisuals()[0];  // Added charts go to the top of the page.
  check(added.metric === 'p99_ttft' && /Time to First Token/.test(added.title),
      `"Add p99 ttft latency by model" adds a first-token chart: ${added.metric} / ${added.title}`);
}
els.btnResetPage.fire('click');

// Tool invocations need a tool name, as in the published report, and a pie's
// centre counts the same rows as its slices.
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'named-1', content: {tool: 'tool-a'}},
  {timestamp: '2026-07-16T10:00:01Z', event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: 'named-2', content: {tool: 'tool-b'}},
  ...Array.from({length: 3}, (_, i) => ({
    timestamp: `2026-07-16T10:00:0${2 + i}Z`, event_type: 'TOOL_COMPLETED', agent: 'a',
    invocation_id: `unnamed-${i}`})),
]));
ask('Tool usage: tool calls by agent and the tool mix');
check(kpiValue('Tool Invocations') === '2',
    `rows without a tool name are not tool invocations: ${kpiValue('Tool Invocations')}`);
check(/>2<\/text><text[^>]*>Distinct total</.test(bodyOf('Tool Invocations')),
    'the pie centre counts the same rows as its slices');

// #778 review: a centre that must leave out rows with no value for the
// grouping, independent of the metric's own filters. One LLM call has a
// model and one has none: the KPI counts 2, the "by Model" pie centre 1.
importRows(JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: 'with-model', attributes: {model: 'm1'}},
  {timestamp: '2026-07-16T10:00:01Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: 'no-model'},
]));
ask('LLM interactions and model usage over time');
check(kpiValue('LLM Calls') === '2', `both calls are LLM calls: ${kpiValue('LLM Calls')}`);
check(/>1<\/text><text[^>]*>Distinct total</.test(bodyOf('LLM Calls by Model')),
    `the LLM Calls by Model centre leaves out the call with no model: ${
        (bodyOf('LLM Calls by Model').match(/>(\d+)<\/text><text[^>]*>Distinct total</) ||
         ['', 'none'])[1]}`);

// #778 review: a top-N pie (no "Other") counts only the members it draws.
// Seven users with one session each; "Top 5 Users by Sessions" as a pie
// draws 5, so its centre is 5, not 7.
importRows(JSON.stringify(Array.from({length: 7}, (_, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent: 'a',
  user_id: `user-${i + 1}`, session_id: `sess-${i + 1}`, span_id: `u${i}`}))));
ask('User analytics: top users by sessions and events');
setType('Top 5 Users by Sessions', 'donut');
{
  const pie = bodyOf('Top 5 Users by Sessions');
  check(!/Other \(/.test(pie) && />5<\/text><text[^>]*>Distinct total</.test(pie),
      `a top-5 pie's centre counts only the 5 drawn users: ${
          (pie.match(/>(\d+)<\/text><text[^>]*>Distinct total</) || ['', 'none'])[1]}`);
}
els.btnResetPage.fire('click');

// #778 review: two percentiles in one prompt pair each with its own phrase.
importRows(JSON.stringify(Array.from({length: 20}, (_, i) => ({
  timestamp: `2026-07-16T10:00:${String(i).padStart(2, '0')}Z`,
  event_type: 'LLM_RESPONSE', agent: 'p', span_id: `q${i}`, attributes: {model: 'm'},
  latency_ms: {total_ms: (i + 1) * 10, time_to_first_token_ms: (i + 1) * 2}}))));
ask('Add p50 LLM latency and p99 ttft by model');
check(activeVisuals()[0].metric === 'p99_ttft',
    `"p50 LLM latency and p99 ttft" adds P99 first token: ${activeVisuals()[0].metric}`);
ask('Show p50 LLM latency and p99 ttft by model');
check(activeVisuals().some((v) => v.metric === 'p99_ttft' && v.dim === 'model'),
    '"p50 LLM latency and p99 ttft" builds the P99 first-token page');
els.btnResetPage.fire('click');

// A shared LLM call in two folded models counts once in Other.
importRows(JSON.stringify([
  ...Array.from({length: 5}, (_, i) => ({
    timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: `s${i}`, attributes: {model: `model-${i + 1}`}})),
  {timestamp: '2026-07-16T10:00:05Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: 'shared', attributes: {model: 'model-6'}},
  {timestamp: '2026-07-16T10:00:06Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: 'shared', attributes: {model: 'model-7'}},
  {timestamp: '2026-07-16T10:00:07Z', event_type: 'LLM_RESPONSE', agent: 'a',
    trace_id: 't', span_id: 's8', attributes: {model: 'model-8'}},
]));
ask('LLM interactions and model usage over time');
{
  const pie = bodyOf('LLM Calls by Model');
  // Other = models 6-8 = 2 distinct calls of 7; summing would give 3 of 8.
  check(/Other \(3\)/.test(pie) && />28\.6%</.test(pie) && !/>37\.5%</.test(pie),
      'the LLM Calls Other slice counts a shared call once');
}

// Donut members are one tab stop each (the legend row); the slice is not.
els.btnResetSample.fire('click');
ask('Tool usage: tool calls by agent and the tool mix');
{
  const pie = bodyOf('Tool Invocations');
  check(/class="chart-slice"[^>]*tabindex="-1"/.test(pie) &&
      /class="donut-legend-row"[^>]*tabindex="0"/.test(pie),
      'donut slices are not tab stops; legend rows are');
}

// Keyboard focus comes back to the same member after a cross-filter redraw.
ask('Token consumption and cache hit rate by agent');
{
  const visId = activeVisuals().find((v) => v.title === 'Token Usage by Agent').id;
  const label = 'Filter by some-agent';
  const target = {getAttribute: (a) => (a === 'aria-label' ? label : null),
    focus() { focusedEl = target; }};
  const root = {querySelectorAll: (s) => (s === '[aria-label]' ? [target] : [])};
  const focusBtn = {dataset: {focus: visId}, closest: (s) => (s === '.vis-card' ? root : null)};
  const card = {querySelector: (s) => (s === '[data-focus]' ? {dataset: {focus: visId}} : null)};
  const savedQsa = document.querySelectorAll;
  document.activeElement = {getAttribute: (a) => (a === 'aria-label' ? label : null),
    closest: (s) => (s === '.vis-card' ? card : null)};
  document.querySelectorAll = (s) => (s === '[data-focus]' ? [focusBtn] : savedQsa(s));
  const body = cardFor('Token Usage by Agent').querySelector('.vis-body');
  const bar = (body.matched || []).find((e) => e.dataset.idx !== undefined &&
      (e.listeners.keydown || []).length);
  focusedEl = null;
  if (bar) bar.fire('keydown', {key: 'Enter'});
  check(focusedEl === target, 'keyboard focus returns to the member after a cross-filter');
  document.querySelectorAll = savedQsa;
  delete document.activeElement;
  els.btnClearFilters.fire('click');

  // In the Focus dialog, a member that leaves the redrawn chart hands focus to
  // the dialog's Close button instead of dropping it.
  document.activeElement = {getAttribute: (a) => (a === 'aria-label' ? 'Filter by gone' : null),
    closest: (s) => (s === '#focusModal' ? els.focusModal : null)};
  focusedEl = null;
  if (bar) bar.fire('keydown', {key: 'Enter'});
  check(focusedEl === els.btnCloseFocus,
      'a member that leaves the Focus dialog chart moves focus to its Close button');
  delete document.activeElement;
  els.btnClearFilters.fire('click');
}

// Closing the Focus dialog after a redraw focuses the new Focus button.
{
  const visId = activeVisuals().find((v) => v.title === 'Token Usage by Agent').id;
  const opener = cardFor('Token Usage by Agent').querySelector('[data-focus]');
  (opener.listeners.click || []).forEach((fn) => fn({}));
  opener.isConnected = false;
  const fresh = new StubElement();
  document.querySelector = (s) => (s === `[data-focus="${visId}"]` ? fresh : null);
  els.btnCloseFocus.fire('click');
  check(focusedEl === fresh, 'closing Focus after a redraw focuses the new Focus button');
  delete document.querySelector;
}

if (failures.length) {
  console.error(`FAILED:\n- ${failures.join('\n- ')}`);
  process.exit(1);
}
console.log(`ok: ${prompts.length} prompts, ${ids.length} element ids`);
