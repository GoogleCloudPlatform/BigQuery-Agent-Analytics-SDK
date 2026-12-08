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

// Headless smoke test for dashboards/power_bi/copilot/app.js.
//
// Usage: node tests/power_bi_copilot_smoke.js dashboards/power_bi/copilot/app.js
//
// Boots the app against a minimal DOM stub built from the element ids in
// index.html, then drives it through prompts, SQL generation, import, and CSV
// export. Exits non-zero with a list of failures.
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
  // One stable child per selector, so code that renders into
  // card.querySelector('.vis-body') can be inspected afterwards.
  querySelector(selector) {
    this.queried = this.queried || {};
    if (!this.queried[selector]) {
      this.queried[selector] = new StubElement();
      created.push(this.queried[selector]);
    }
    return this.queried[selector];
  }
  // Returns stub elements for the tags in innerHTML that match a simple
  // selector (tag, .class, [attr], and :not(.class)), with their data-*
  // attributes, so the app's event binding runs and tests can fire them.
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
  focus() {}
  click() {}
}

// Every element the app creates or queries, for checks on rendered charts.
const created = [];
const els = Object.fromEntries(ids.map((id) => [id, new StubElement(id)]));
els.slicerDate.value = '30';
const missing = new Set();
const downloads = [];

global.document = {
  documentElement: {setAttribute() {}},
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

// Like a browser textarea, the import box reports CR and CRLF as LF.
{
  let raw = '';
  Object.defineProperty(els.importText, 'value', {
    get: () => raw.replace(/\r\n?/g, '\n'),
    set: (v) => {
      raw = String(v);
    },
  });
}
// Reads a "file" synchronously; the app's change handler gets its text.
global.FileReader = class {
  readAsText(file) {
    this.result = file.text;
    this.onload();
  }
};
// Imports text as a chosen file, the way exports are loaded back.
const importFile = (text) => {
  els.importFile.fire('change', {target: {files: [{text}]}});
  els.btnApplyImport.fire('click');
  return els.importStatus.textContent;
};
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
check(/kpi-card/.test(els.kpiGrid.innerHTML), 'the default page renders KPI cards');
check(els.pageTitle.textContent === 'Agent Activity Overview', 'default page title');

const prompts = [
  ['Show p95 LLM latency and time to first token by model', 'Latency'],
  ['Token usage and cache hit rate by agent', 'Token Consumption & Caching'],
  ['Which tools fail most, with recent error messages', 'Errors'],
  ['Tool usage: tool calls by agent and the tool mix', 'Tool Usage'],
  ['Compare events by event type as a pie', 'Events by Event type'],
  ['Overview of sessions and users for the last 7 days', 'Agent Activity Overview'],
];
for (const [prompt, title] of prompts) {
  els.promptInput.value = prompt;
  els.promptForm.fire('submit');
  check(els.pageTitle.textContent === title,
      `"${prompt}" built "${els.pageTitle.textContent}", want "${title}"`);
  check(!/NaN|undefined/.test(els.kpiGrid.innerHTML + els.smartNarrative.innerHTML),
      `"${prompt}" renders NaN or undefined`);
}
check(els.slicerDate.value === '7', '"last 7 days" sets the window slicer');

els.btnShowSql.fire('click');
const sql = els.sqlModalCode.textContent;
check(sql.includes('CREATE TEMP TABLE events AS'), 'SQL creates the temp table');
check(sql.includes('FROM `your-project.your_dataset.agent_events`'), 'SQL reads the table');
check(sql.includes('INTERVAL 7 DAY'), 'SQL uses the selected window');
check(sql.includes('DECLARE window_end DATE'),
    'SQL anchors the window on the newest day with data, like the page');
check(/GROUP BY period/.test(sql), 'KPI SQL returns the previous window too');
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
check(!els.slicerAgent.innerHTML.includes('<img'), 'agent names are escaped in the slicer');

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

// Returns the rows of a CSV export as objects keyed by header.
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

// Zone-less timestamps are UTC, whatever the local time zone.
const exported = csvRows(guarded);
check(exported.some((r) => r.timestamp === '2026-07-16T23:30:00.000Z' &&
    r.event_date === '2026-07-16'), 'a zone-less timestamp is read as UTC');
check(exported.some((r) => r.timestamp === '2026-07-16T22:00:00.000Z'),
    'a "UTC"-suffixed timestamp is read as UTC');

// Token totals from the SDK logger and from content.usage.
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
// Per-day members can't be filtered, so try members until one filters.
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
const pagesBefore = els.pageTabs.innerHTML;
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
    '"+ Prompt a new page" switches to new-page mode');
els.modeModifyPage.fire('click');
els.promptInput.value = 'Make a new page with a bar chart of llm calls by model';
els.promptForm.fire('submit');
check(els.pageTitle.textContent === 'LLM calls by Model',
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

// The formula guard round-trips values that already start with an
// apostrophe, and other CSVs keep a leading apostrophe.
els.importText.value = JSON.stringify(['\'@x', '\'=x', '\'--flag', '@x'].map((agent, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent})));
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
els.importText.value = downloads[downloads.length - 1];
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
const agents = csvRows(downloads[downloads.length - 1]).map((r) => r.agent).sort();
check(JSON.stringify(agents) === JSON.stringify(['\'\'--flag', '\'\'=x', '\'\'@x', '\'@x']),
    `apostrophe-leading values round-trip: ${JSON.stringify(agents)}`);
els.importText.value = 'timestamp,event_type,error_message\r\n' +
    '2026-07-16T10:00:00Z,TOOL_ERROR,\'--flag\r\n';
els.btnApplyImport.fire('click');
els.tableSearch.value = '';
els.btnExportCsv.fire('click');
check(csvRows(downloads[downloads.length - 1])[0].error_message === '\'\'--flag',
    'a CSV from elsewhere keeps its leading apostrophe');

// Timestamps: microsecond epochs, exponent notation, short/spaced offsets.
els.importText.value = JSON.stringify([
  {timestamp: '1784196000000000', event_type: 'LLM_RESPONSE', agent: 'us'},
  {timestamp: '1.784196E9', event_type: 'LLM_RESPONSE', agent: 'exp'},
  {timestamp: '2026-07-16 10:00:00+00', event_type: 'LLM_RESPONSE', agent: 'o1'},
  {timestamp: '2026-07-16 10:00:00 +00:00', event_type: 'LLM_RESPONSE', agent: 'o2'},
  {timestamp: '99999999999999999999', event_type: 'LLM_RESPONSE', agent: 'huge'},
]);
els.btnApplyImport.fire('click');
check(/Loaded 4 rows; skipped 1/.test(els.importStatus.textContent),
    `timestamp forms import: ${els.importStatus.textContent}`);

// A damaged first JSON Lines record doesn't send the paste to the CSV parser.
const goodLine = JSON.stringify(
    {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE'});
els.importText.value = ['"timestamp": "2026-07-16T10:00"}', goodLine, goodLine]
    .join('\n');
els.btnApplyImport.fire('click');
check(/Loaded 2 rows; skipped 1/.test(els.importStatus.textContent),
    `damaged first JSON Lines record: ${els.importStatus.textContent}`);

// A failed LLM_RESPONSE counts in the error rate, on the page and in SQL.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    status: 'ERROR', error_message: 'quota'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'a',
    status: 'OK'},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Which tools fail most, with recent error messages';
els.promptForm.fire('submit');
check(/50\.0%/.test(els.kpiGrid.innerHTML),
    `an error-status LLM_RESPONSE counts in the error rate: ${
        (els.kpiGrid.innerHTML.match(/[\d.]+%/) || [])[0]}`);
els.btnShowSql.fire('click');
const errSql = els.sqlModalCode.textContent;
check(/event_type IN \('LLM_RESPONSE', 'TOOL_COMPLETED'\) AND status = 'ERROR'/.test(errSql),
    'the error-rate SQL counts error-status responses');
check(/COALESCE\(NULLIF\(UPPER\(status\), ''\), 'OK'\) AS status/.test(errSql),
    'SQL upper-cases status once and treats a missing one as OK, like the page');
check(/COALESCE\(NULLIF\(JSON_VALUE\(@@ATTRIBUTES@@, '\$\.model'\), ''\)/.test(errSql),
    'an empty attributes.model falls back to model_version in SQL');
check(/TIMESTAMP '0001-01-01'/.test(errSql), 'the fallback anchor covers pre-1970 timestamps');

// No cached-token telemetry shows unknown; an explicit zero is a real 0%.
els.importText.value = JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a',
  attributes: {usage_metadata: {prompt_token_count: 100, total_token_count: 120}}}]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Token usage and cache hit rate by agent';
els.promptForm.fire('submit');
check(!/>0\.0%</.test(els.kpiGrid.innerHTML),
    'missing cache telemetry is not shown as a 0% hit rate');
els.importText.value = JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a', attributes: {usage_metadata: {
    prompt_token_count: 100, cached_content_token_count: 0, total_token_count: 120}}}]);
els.btnApplyImport.fire('click');
check(/>0\.0%</.test(els.kpiGrid.innerHTML), 'an explicit zero cached count is 0%');

// An export with multiline diagnostics re-imports as CSV.
const diag = 'trace:\n{"code": 1}\n{"code": 2}\n{"code": 3}';
els.importText.value = JSON.stringify([0, 1, 2].map((i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'TOOL_ERROR', agent: 'm',
  status: 'ERROR', error_message: diag})));
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
els.importText.value = downloads[downloads.length - 1];
els.btnApplyImport.fire('click');
check(/Loaded 3 rows\./.test(els.importStatus.textContent),
    `a multiline export re-imports: ${els.importStatus.textContent}`);

// A CSV from elsewhere with the same 21 data columns keeps its apostrophe.
const dataCols = downloads[downloads.length - 1].split('\r\n')[0].split(',')
    .filter((c) => c !== 'copilot_formula_guard');
check(dataCols.length === 21, `export has 21 data columns: ${dataCols.length}`);
els.importText.value = dataCols.join(',') + '\r\n' + dataCols.map((c) =>
    (c === 'timestamp' ? '2026-07-16T10:00:00Z' :
     c === 'event_type' ? 'TOOL_ERROR' : c === 'error_message' ? '\'--flag' : ''))
    .join(',') + '\r\n';
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
check(csvRows(downloads[downloads.length - 1])[0].error_message === '\'\'--flag',
    'a same-column CSV from elsewhere keeps its leading apostrophe');

// ===== Follow-ups from issue #611 =====

// Returns the SQL statement for the KPI query, so checks don't match text
// elsewhere in the script.
const kpiSql = (sqlText) => (sqlText.split(';').find((st) => /AS period/.test(st)) || '');

// 1. An agent literally named "agent" doesn't turn "by agent" into a filter.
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

// 2. "Failed calls only" keeps failed events that have no status.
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

// 3. Cached tokens in content.usage count; absent stays distinct from zero.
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

// 4 + 6. Missing payload columns and UTC day boundaries.
const fuSql = els.sqlModalCode.textContent;
check(/INFORMATION_SCHEMA\.COLUMNS/.test(fuSql) && /EXECUTE IMMEDIATE/.test(fuSql) &&
    /IF\('attributes' IN UNNEST\(present\), 'attributes',/.test(fuSql),
    'the temp table only reads payload columns that exist');
check(!/\bDATE\(timestamp\)/.test(fuSql) && /DATE\(timestamp, 'UTC'\)/.test(fuSql) &&
    /INTERVAL 1 DAY\), 'UTC'\)/.test(fuSql), 'SQL day boundaries are UTC');

// 7. A line over a category is capped and its SQL has a LIMIT.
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
// A point on the user line cross-filters; per-day points don't offer to.
const userDot = created.filter((e) => /<polyline/.test(e.innerHTML) &&
    />u\d+<\/text>/.test(e.innerHTML)).flatMap((e) => e.matched || [])
    .find((e) => (e.listeners.click || []).length);
check(Boolean(userDot), 'categorical line points get a click handler');
if (userDot) {
  userDot.fire('click');
  check(/filter-pill/.test(els.filterPills.innerHTML), 'clicking a categorical line point filters');
  els.btnClearFilters.fire('click');
}
els.promptInput.value = 'switch to bar';
els.promptForm.fire('submit');
const dayBar = created.filter((e) => /class="chart-bar"/.test(e.innerHTML) &&
    /2026-07-16/.test(e.innerHTML)).flatMap((e) => e.matched || [])
    .find((e) => (e.listeners.mousemove || []).length);
check(Boolean(dayBar), 'per-day bars render');
if (dayBar) {
  dayBar.fire('mousemove', {clientX: 0, clientY: 0});
  check(!/Click to cross-filter/.test(els.chartTooltip.innerHTML),
      'per-day bars do not claim to cross-filter');
}
els.promptInput.value = 'switch to line';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/GROUP BY user_id\nHAVING sessions IS NOT NULL\nORDER BY sessions DESC, user_id\nLIMIT 10;/
    .test(els.sqlModalCode.textContent), 'a categorical line SQL has LIMIT 10');

// 8. The formula guard covers a trigger after ";" or a tab, reversibly.
els.importText.value = JSON.stringify(['x;=1+1;y', 'a\t@b', 'p;\'=q', 'plain;text']
    .map((agent, i) => ({timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent})));
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
const midCsv = downloads[downloads.length - 1];
check(midCsv.includes('x;\'=1+1;y') && midCsv.includes('a\t\'@b'),
    'a formula trigger after ; or a tab is neutralized');
els.importText.value = midCsv;
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === midCsv, 'the mid-cell guard round-trips');

// Smaller: microseconds keep the order of same-millisecond rows.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16 10:00:00.123400 UTC', event_type: 'TOOL_ERROR', agent: 'first',
    status: 'ERROR', error_message: 'first'},
  {timestamp: '2026-07-16 10:00:00.123900 UTC', event_type: 'TOOL_ERROR', agent: 'second',
    status: 'ERROR', error_message: 'second'},
]);
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
const usRows = csvRows(downloads[downloads.length - 1]);
check(usRows[0].agent === 'second' && usRows[0].timestamp === '2026-07-16T10:00:00.123900Z',
    `microseconds are kept for order and export: ${usRows.map((r) => r.timestamp).join(', ')}`);

// Smaller: the error-rate check looks at the KPI query's own expression.
els.promptInput.value = 'Which tools fail most, with recent error messages';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/100 \* SAFE_DIVIDE\(COUNTIF\(\(event_type IN \('LLM_ERROR', 'TOOL_ERROR'\) OR \(event_type IN \('LLM_RESPONSE', 'TOOL_COMPLETED'\) AND status = 'ERROR'\)\)\), COUNTIF\(event_type IN \('LLM_RESPONSE', 'LLM_ERROR', 'TOOL_COMPLETED', 'TOOL_ERROR'\)\)\) AS error_rate/
    .test(kpiSql(els.sqlModalCode.textContent)), 'the KPI error-rate expression uses the failed-call rule');

// Smaller: a row-capped import doesn't compare against a partial window.
els.importText.value = JSON.stringify(Array.from({length: 12}, (_, i) => ({
  timestamp: `2026-07-${String(5 + i).padStart(2, '0')}T10:00:00Z`,
  event_type: 'LLM_RESPONSE', agent: 'a', session_id: `s${i}`})));
els.btnApplyImport.fire('click');
els.slicerDate.fire('change', {target: {value: '7'}});
els.promptInput.value = 'Overview of sessions and users';
els.promptForm.fire('submit');
// The "pts" alternative was added in #659 (characterization: a partial
// window already showed no delta).
check(!/[+-]\d+(\.\d+)?(%| pts)/.test(
    els.kpiGrid.innerHTML.replace(/class="kpi-value[\s\S]*?<\/div>/g, '')),
    'deltas need a fully covered previous window');

// ===== Follow-ups from issue #659 =====

// 1. Guard shapes: separator at the start, tab-leading formulas, ";\t" runs,
// and a tab-leading "'=x" all neutralize and round-trip.
const shapes = [';=SUM(A1)', '\t=cmd', 'a;\t=1', '\t\'=x', ';\t;@x', 'ok;plain'];
els.importText.value = JSON.stringify(shapes.map((agent, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent})));
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
const shapeCsv = downloads[downloads.length - 1];
// Split every exported agent cell the way a spreadsheet might: no piece may
// start (after spaces) with a formula character.
const pieces = csvRows(shapeCsv).flatMap((r) => r.agent.split(/[;\t]/));
check(pieces.every((piece) => !/^ *[=+\-@]/.test(piece)),
    `no piece is a bare formula after splitting: ${JSON.stringify(pieces)}`);
els.importText.value = shapeCsv;
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === shapeCsv,
    'separator-leading and tab-leading guards round-trip');

// 3. "Failed calls only" has a label in the pill and the narrative.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_ERROR', agent: 'a'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'a'},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Which tools fail most, failed calls only';
els.promptForm.fire('submit');
check(/Failed calls:<\/span>/.test(els.filterPills.innerHTML) &&
    /aria-label="Remove Failed calls filter"/.test(els.filterPills.innerHTML),
    'the failed-calls pill has a label');
check(/failed calls only/.test(els.smartNarrative.innerHTML) &&
    !/filtered to <b>\s*=/.test(els.smartNarrative.innerHTML),
    'the narrative names the failed-calls filter');
els.btnResetPage.fire('click');

// 4. "by <member>" still filters; "by <dimension>" groups.
els.importText.value = JSON.stringify([
  {timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'root_agent'},
  {timestamp: '2026-07-16T10:01:00Z', event_type: 'LLM_RESPONSE', agent: 'agent'},
]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'LLM calls by root_agent';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/agent = 'root_agent'/.test(els.sqlModalCode.textContent),
    '"by root_agent" still filters to that agent');
els.btnResetPage.fire('click');
// 5. "agent = agent" filters to the agent named agent (explicit form).
// Characterization: this already worked before #659.
els.promptInput.value = 'LLM calls where agent = agent';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/agent = 'agent'/.test(els.sqlModalCode.textContent),
    '"agent = agent" filters to the agent named agent');
els.btnResetPage.fire('click');

// 5. prompt_tokens_details.cached_tokens counts on the page.
// Characterization: this already worked before #659.
els.importText.value = JSON.stringify([{timestamp: '2026-07-16T10:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'a',
  content: {usage: {prompt: 100, total: 120, prompt_tokens_details: {cached_tokens: 25}}}}]);
els.btnApplyImport.fire('click');
els.promptInput.value = 'Token usage and cache hit rate by agent';
els.promptForm.fire('submit');
check(/>25\.0%</.test(els.kpiGrid.innerHTML),
    'prompt_tokens_details.cached_tokens counts toward the cache hit rate');

// 5. A covered previous window shows a signed delta (% or pts).
// Characterization: this already worked before #659.
els.importText.value = JSON.stringify(Array.from({length: 14}, (_, i) => ({
  timestamp: `2026-07-${String(3 + i).padStart(2, '0')}T10:00:00Z`,
  event_type: i % 2 ? 'LLM_ERROR' : 'LLM_RESPONSE', agent: 'a',
  session_id: `s${i < 7 ? 0 : i}`})));
els.btnApplyImport.fire('click');
els.slicerDate.fire('change', {target: {value: '7'}});
els.promptInput.value = 'Overview of sessions and users';
els.promptForm.fire('submit');
const deltaRe = /[+-]\d+(\.\d+)?(%| pts)/;
check(deltaRe.test(els.kpiGrid.innerHTML.replace(/class="kpi-value[\s\S]*?<\/div>/g, '')),
    'a covered previous window shows a signed delta');

// 5. Per-day line points don't look or act clickable.
const dayLine = created.filter((e) => /<polyline/.test(e.innerHTML) &&
    />07-1\d<\/text>/.test(e.innerHTML));
check(dayLine.length > 0 && dayLine.every((e) => !/<circle[^>]*cursor:pointer/.test(e.innerHTML)),
    'per-day line points have no pointer cursor');
check(dayLine.flatMap((e) => e.matched || []).every((e) => !(e.listeners.click || []).length),
    'per-day line points have no click handler');

// 5. Empty dimension members stay out of the copied SQL, as on the page.
els.btnShowSql.fire('click');
check(/NULLIF\(event_type, ''\) IS NOT NULL/.test(els.sqlModalCode.textContent),
    'copied SQL drops empty dimension members');

// ===== Follow-ups from issue #679 =====

// Guard shapes with leading spaces, no-break / ideographic spaces, a BOM,
// full-width triggers, a CR or tab at the cell start, and CRLF text after
// ";" (which must stay unguarded). All neutralize and round-trip.
const shapes2 = [' =1', 'a; =1', '\u00a0=1', '\u3000+1', '\ufeff@x', '\uff1dcmd',
  '\rplain', '\tplain', 'line1;\r\nline2'];
els.importText.value = JSON.stringify(shapes2.map((agent, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent})));
els.btnApplyImport.fire('click');
els.btnExportCsv.fire('click');
const shapeCsv2 = downloads[downloads.length - 1];
// Cells with CR/LF are quoted, so check the guarded text directly.
const guardedForms = ['\' =1', 'a;\' =1', '\'\u00a0=1', '\'\u3000+1', '\'\ufeff@x',
  '\'\uff1dcmd'];
check(guardedForms.every((g) => shapeCsv2.includes(g)),
    `whitespace and full-width formula pieces are guarded: ${JSON.stringify(
        guardedForms.filter((g) => !shapeCsv2.includes(g)))}`);
check(shapeCsv2.includes('\'\rplain') && shapeCsv2.includes('\'\tplain'),
    'a CR or tab at the cell start is guarded');
check(shapeCsv2.includes('line1;\r\nline2'), 'CRLF text after ";" is not guarded');
importFile(shapeCsv2);
check(new RegExp(`Loaded ${shapes2.length} rows\\.`).test(els.importStatus.textContent),
    `all whitespace shapes re-import: ${els.importStatus.textContent}`);
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === shapeCsv2, 'whitespace shapes round-trip');

// The export marker is versioned (see the #682 cases for older versions).
check(/,v4\r\n/.test(shapeCsv2 + '\r\n'), 'export rows carry guard version v4');

// A missing event type is UNKNOWN in the copied SQL, as on the page.
els.promptInput.value = 'Compare events by event type as a pie';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(/COALESCE\(NULLIF\(event_type, ''\), 'UNKNOWN'\) AS event_type/.test(
    els.sqlModalCode.textContent), 'SQL treats a missing event type as UNKNOWN');

// ===== Follow-ups from issue #682 =====

// A small RFC 4180 reader, so checks compare whole fields per row rather
// than substrings of the file.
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
const importRows = (csvText) => importFile(csvText);
// Rows the explorer search finds (Export writes nothing when none match).
const searchCount = (query) => {
  const before = downloads.length;
  els.tableSearch.value = query;
  els.btnExportCsv.fire('click');
  els.tableSearch.value = '';
  return downloads.length === before ? 0 :
      parseCsvRows(downloads[downloads.length - 1]).length;
};

// 1. A v1 export decodes where all three v1 exporters agree: the guard
// apostrophes on '@ops and '--timeout go, and a literal leading apostrophe
// stays. x;'=1+1 is kept as written: the earliest exporter didn't guard after
// ";", so it can't tell a guard apostrophe from a literal one there (before
// #686 this decoded to x;=1+1).
const V1_EXPORT = "timestamp,event_date,event_type,agent,model,tool,user_id,session_id,invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,copilot_formula_guard\r\n2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,x;'=1+1,,,u1,,,,row-1,OK,''@literal,false,,,,,,,,v1\r\n2026-07-16T10:00:00.000Z,2026-07-16,TOOL_ERROR,a,,,'@ops,,,,row-0,ERROR,'--timeout requires a value,false,,,,,,,,v1";
check(/Loaded 2 rows\./.test(importRows(V1_EXPORT)), 'the v1 fixture imports');
check(searchCount('\'@ops') === 0 && searchCount('@ops') === 1,
    'a v1 guard apostrophe is removed on import (@ops)');
check(searchCount('\'--timeout') === 0 && searchCount('--timeout requires') === 1,
    'a v1 guard apostrophe is removed on import (--timeout ...)');
check(searchCount('\'@literal') === 1, 'a literal leading apostrophe in v1 data stays');
els.btnExportCsv.fire('click');
const v1Reexported = parseCsvRows(downloads[downloads.length - 1]);
const v1ToolRow = v1Reexported.find((r) => r.event_type === 'TOOL_ERROR');
const v1LlmRow = v1Reexported.find((r) => r.event_type === 'LLM_RESPONSE');
check(v1LlmRow !== undefined && v1LlmRow.agent === 'x;\'\'=1+1',
    `an ambiguous mid-cell v1 guard is kept as written: ${JSON.stringify(v1LlmRow && v1LlmRow.agent)}`);
check(v1ToolRow !== undefined && v1ToolRow.user_id === '\'@ops' &&
    v1Reexported.every((r) => r.copilot_formula_guard === 'v4'),
    'v1 data exports again as the current version');

// An unknown guard version is kept as written.
importRows(V1_EXPORT.replace(/,v1(?=\r\n|$)/g, ',v9'));
check(searchCount('\'@ops') === 1, 'a row with an unknown guard version is kept as written');

// 3 + smaller: per-row expectations for each shape, including a quote after
// ";", U+0085, an LF at the start, and each full-width trigger.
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

// ===== Follow-ups from issue #686 =====

// Real exports from the v2 (262def4) and v3 (0528a67) exporters, with values
// on which the rule sets disagree. Decoding each with its own rules must
// give back exactly the original values: importing the fixture and exporting
// again has to match importing the original values as JSON and exporting.
const FIXTURE_VALUES = ['a;\rb', '\'"=1+1', '\'\nplain', '\u00a0=1', 'x\n=1+1;y',
  'x; "=1+1;', '\'@literal', '@ops'];
// Imports `text` as a file and returns the export of what loaded. It first
// loads a different one-row seed, and requires that every row of `text`
// loads and that the export is a new download, so a rejected import (which
// keeps the earlier rows) or a skipped export can't pass as a match.
const SEED = JSON.stringify([{timestamp: '2026-07-01T00:00:00Z',
  event_type: 'LLM_RESPONSE', agent: 'seed'}]);
const exportOf = (text) => {
  importFile(SEED);
  const want = text.trim().startsWith('[') ? JSON.parse(text).length :
      parseCsvRows(text).length;
  const status = importFile(text);
  check(status === `Loaded ${want} rows.`,
      `a fixture loads all ${want} rows: ${status}`);
  const before = downloads.length;
  els.tableSearch.value = '';
  els.btnExportCsv.fire('click');
  check(downloads.length === before + 1, 'a fixture export writes a new file');
  return downloads.length === before + 1 ? downloads[downloads.length - 1] :
      `<no export: ${status}>`;
};
const fromValues = exportOf(JSON.stringify(FIXTURE_VALUES.map((v, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE',
  agent: `fx${i}`, error_message: v}))));
const V2_EXPORT = "timestamp,event_date,event_type,agent,model,tool,user_id,session_id,invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,copilot_formula_guard\r\n2026-07-16T10:00:07.000Z,2026-07-16,LLM_RESPONSE,fx7,,,,,,,row-7,OK,'@ops,false,,,,,,,,v2\r\n2026-07-16T10:00:06.000Z,2026-07-16,LLM_RESPONSE,fx6,,,,,,,row-6,OK,''@literal,false,,,,,,,,v2\r\n2026-07-16T10:00:05.000Z,2026-07-16,LLM_RESPONSE,fx5,,,,,,,row-5,OK,\"x; \"\"=1+1;\",false,,,,,,,,v2\r\n2026-07-16T10:00:04.000Z,2026-07-16,LLM_RESPONSE,fx4,,,,,,,row-4,OK,\"x\n=1+1;y\",false,,,,,,,,v2\r\n2026-07-16T10:00:03.000Z,2026-07-16,LLM_RESPONSE,fx3,,,,,,,row-3,OK,'\u00a0=1,false,,,,,,,,v2\r\n2026-07-16T10:00:02.000Z,2026-07-16,LLM_RESPONSE,fx2,,,,,,,row-2,OK,\"'\nplain\",false,,,,,,,,v2\r\n2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,fx1,,,,,,,row-1,OK,\"'\"\"=1+1\",false,,,,,,,,v2\r\n2026-07-16T10:00:00.000Z,2026-07-16,LLM_RESPONSE,fx0,,,,,,,row-0,OK,\"a;\rb\",false,,,,,,,,v2";
const V3_EXPORT = "timestamp,event_date,event_type,agent,model,tool,user_id,session_id,invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,copilot_formula_guard\r\n2026-07-16T10:00:07.000Z,2026-07-16,LLM_RESPONSE,fx7,,,,,,,row-7,OK,'@ops,false,,,,,,,,v3\r\n2026-07-16T10:00:06.000Z,2026-07-16,LLM_RESPONSE,fx6,,,,,,,row-6,OK,''@literal,false,,,,,,,,v3\r\n2026-07-16T10:00:05.000Z,2026-07-16,LLM_RESPONSE,fx5,,,,,,,row-5,OK,\"x; \"\"=1+1;\",false,,,,,,,,v3\r\n2026-07-16T10:00:04.000Z,2026-07-16,LLM_RESPONSE,fx4,,,,,,,row-4,OK,\"x\n=1+1;y\",false,,,,,,,,v3\r\n2026-07-16T10:00:03.000Z,2026-07-16,LLM_RESPONSE,fx3,,,,,,,row-3,OK,'\u00a0=1,false,,,,,,,,v3\r\n2026-07-16T10:00:02.000Z,2026-07-16,LLM_RESPONSE,fx2,,,,,,,row-2,OK,\"''\nplain\",false,,,,,,,,v3\r\n2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,fx1,,,,,,,row-1,OK,\"''\"\"=1+1\",false,,,,,,,,v3\r\n2026-07-16T10:00:00.000Z,2026-07-16,LLM_RESPONSE,fx0,,,,,,,row-0,OK,\"a;\rb\",false,,,,,,,,v3";
check(exportOf(V2_EXPORT) === fromValues, 'a v2 export decodes exactly with the v2 rules');
check(exportOf(V3_EXPORT) === fromValues, 'a v3 export decodes exactly with the v3 rules');
// Decoding with the wrong rules would change some values.
check(exportOf(V2_EXPORT.replace(/,v2(?=\r\n|$)/g, ',v3')) !== fromValues,
    'the fixture values tell the v2 and v3 rules apart');

// A real v3 export (0528a67) of values that v3 leaves alone but v4 would
// read as guarded: an apostrophe and a trigger after a line break (CRLF or a
// lone CR), and an apostrophe, a space, and a quote before a trigger.
const V3_ONLY_VALUES = ['x\r\n\'=1+1', 'x;\' "=1+1', 'x\r\'=1+1'];
const fromV3OnlyValues = exportOf(JSON.stringify(V3_ONLY_VALUES.map((v, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent: `v3x${i}`,
  error_message: v}))));
const V3_ONLY_EXPORT = "timestamp,event_date,event_type,agent,model,tool,user_id,session_id,invocation_id,trace_id,span_id,status,error_message,is_truncated,total_ms,ttft_ms,prompt_tokens,cached_tokens,candidates_tokens,thoughts_tokens,total_tokens,copilot_formula_guard\r\n2026-07-16T10:00:02.000Z,2026-07-16,LLM_RESPONSE,v3x2,,,,,,,row-2,OK,\"x\r'=1+1\",false,,,,,,,,v3\r\n2026-07-16T10:00:01.000Z,2026-07-16,LLM_RESPONSE,v3x1,,,,,,,row-1,OK,\"x;' \"\"=1+1\",false,,,,,,,,v3\r\n2026-07-16T10:00:00.000Z,2026-07-16,LLM_RESPONSE,v3x0,,,,,,,row-0,OK,\"x\r\n'=1+1\",false,,,,,,,,v3";
check(exportOf(V3_ONLY_EXPORT) === fromV3OnlyValues,
    'the v3-only values decode exactly with the v3 rules');
check(exportOf(V3_ONLY_EXPORT.replace(/,v3(?=\r\n|$)/g, ',v4')) !== fromV3OnlyValues,
    'the v3-only values tell the v3 and v4 rules apart');

// v4 treats a lone CR as a separator, as a CSV reader that ends a record
// there would: a formula after it is guarded after the CR, and text without
// a trigger is unchanged.
importRows(JSON.stringify(['x\r=1+1;y', 'a;\r=1+1;y', '\r=1+1;y', 'a;\rb'].map((v, i) => ({
  timestamp: `2026-07-16T10:00:0${i}Z`, event_type: 'LLM_RESPONSE', agent: `cr${i}`,
  error_message: v}))));
els.btnExportCsv.fire('click');
const crCsv = downloads[downloads.length - 1];
const crRows = parseCsvRows(crCsv);
const crWant = ['x\r\'=1+1;y', 'a;\r\'=1+1;y', '\'\r\'=1+1;y', 'a;\rb'];
for (const [i, want] of crWant.entries()) {
  const row = crRows.find((r) => r.agent === `cr${i}`);
  check(row && row.error_message === want, `lone CR shape ${i} exports as ${
      JSON.stringify(want)}, got ${JSON.stringify(row && row.error_message)}`);
}
check(/Loaded 4 rows\./.test(importRows(crCsv)), 'lone CR shapes re-import');
els.btnExportCsv.fire('click');
check(downloads[downloads.length - 1] === crCsv, 'lone CR shapes round-trip');

// The current version guards a formula after a line break inside a cell and
// after a space and a quote.
const fromValuesRows = parseCsvRows(fromValues);
const fxRow = (i) => fromValuesRows.find((r) => r.agent === `fx${i}`) || {};
check(fxRow(4).error_message === 'x\n\'=1+1;y', `a formula after a line break is guarded: ${
    JSON.stringify(fxRow(4).error_message)}`);
check(fxRow(5).error_message === 'x;\' "=1+1;', `a formula after a space and a quote is guarded: ${
    JSON.stringify(fxRow(5).error_message)}`);

// v1 was written by three exporters with different rules; a cell they
// would decode differently is kept as written. This one is a tab-indented
// SQL literal from the earliest exporters.
const ambiguous = 'SELECT\n\t\'@ops\' AS owner';
const v1Header = V1_EXPORT.slice(0, V1_EXPORT.indexOf('\r\n'));
const ambiguousCsv = v1Header + '\r\n' + [
  '2026-07-16T10:00:00.000Z', '2026-07-16', 'LLM_RESPONSE', 'amb', '', '', '',
  '', '', '', 'row-0', 'OK', `"${ambiguous}"`, 'false', '', '', '', '', '', '',
  '', 'v1'].join(',');
check(exportOf(ambiguousCsv) === exportOf(JSON.stringify([{
  timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'amb',
  error_message: ambiguous}])), 'an ambiguous v1 cell is kept as written');

// One cell per exporter that disagrees, so dropping any of the three from
// decodeV1() fails. The SQL literal above: only the earliest (3f5a4cb)
// reads it differently. '\t=cmd: only the last (18dd37d) does, since it
// guarded the trigger after the tab. '=1;\u00a0=2: only the middle one
// (3393d9f) does, since it counted a no-break space before a mid-cell
// trigger.
for (const cell of ['\'\t=cmd', '\'=1;\u00a0=2']) {
  const csvText = v1Header + '\r\n' + [
    '2026-07-16T10:00:00.000Z', '2026-07-16', 'LLM_RESPONSE', 'amb', '', '', '',
    '', '', '', 'row-0', 'OK', `"${cell}"`, 'false', '', '', '', '', '', '',
    '', 'v1'].join(',');
  check(exportOf(csvText) === exportOf(JSON.stringify([{
    timestamp: '2026-07-16T10:00:00Z', event_type: 'LLM_RESPONSE', agent: 'amb',
    error_message: cell}])), `the ambiguous v1 cell ${JSON.stringify(cell)} is kept as written`);
}

// A long run of tabs in a v1 cell decodes quickly.
{
  const tabs = '\'=x' + '\t'.repeat(80000);
  const started = Date.now();
  importRows(v1Header + '\r\n' + [
    '2026-07-16T10:00:00.000Z', '2026-07-16', 'LLM_RESPONSE', 'tabs', '', '', '',
    '', '', '', 'row-0', 'OK', `"${tabs}"`, 'false', '', '', '', '', '', '',
    '', 'v1'].join(','));
  const took = Date.now() - started;
  check(took < 2000, `an 80,000-tab v1 cell imports in ${took} ms`);
}

// BigQuery scripts reject a DECLARE after any other statement, so every
// DECLARE in the copied SQL must come before the first IF, SET, or EXECUTE.
// Splits a GoogleSQL script into top-level statements. Comments (`--`, `#`,
// and block comments) are dropped, and `;` inside quoted strings (including
// triple-quoted ones) or backtick identifiers doesn't end a statement.
const splitStatements = (sqlText) => {
  const statements = [];
  let current = '';
  let i = 0;
  while (i < sqlText.length) {
    const c = sqlText[i];
    const two = sqlText.slice(i, i + 2);
    const three = sqlText.slice(i, i + 3);
    if (two === '--' || c === '#') {
      const end = sqlText.indexOf('\n', i);
      i = end < 0 ? sqlText.length : end;
    } else if (two === '/*') {
      const end = sqlText.indexOf('*/', i + 2);
      i = end < 0 ? sqlText.length : end + 2;
      current += ' ';
    } else if (three === '\'\'\'' || three === '"""') {
      // A backslash escapes the next character, including a quote that
      // would otherwise end the triple-quoted string.
      let j = i + 3;
      while (j < sqlText.length && sqlText.slice(j, j + 3) !== three) {
        j += sqlText[j] === '\\' ? 2 : 1;
      }
      const stop = Math.min(sqlText.length, j + 3);
      current += sqlText.slice(i, stop);
      i = stop;
    } else if (c === '\'' || c === '"' || c === '`') {
      let j = i + 1;
      while (j < sqlText.length && sqlText[j] !== c) j += sqlText[j] === '\\' ? 2 : 1;
      current += sqlText.slice(i, j + 1);
      i = j + 1;
    } else if (c === ';') {
      statements.push(current);
      current = '';
      i += 1;
    } else {
      current += c;
      i += 1;
    }
  }
  statements.push(current);
  return statements.map((st) => st.trim()).filter(Boolean);
};
const statementWords = (sqlText) =>
  splitStatements(sqlText).map((st) => st.split(/\s+/)[0].toUpperCase());
// The variable names a DECLARE statement declares. DECLARE can name several
// variables (`DECLARE a, b DATE`), and a backticked name can hold a comma.
const declaredNames = (st) => {
  const m = st.match(/^DECLARE\s+((?:`[^`]+`|\w+)(?:\s*,\s*(?:`[^`]+`|\w+))*)/i);
  return m ? (m[1].match(/`[^`]+`|\w+/g) || [])
      .map((n) => n.replace(/^`|`$/g, '').toLowerCase()) : [];
};
check(JSON.stringify(declaredNames('DECLARE `a,b`, window_end DATE')) ===
    JSON.stringify(['a,b', 'window_end']),
    `a backticked DECLARE name keeps its comma: ${
        JSON.stringify(declaredNames('DECLARE `a,b`, window_end DATE'))}`);
check(!declaredNames('DECLARE `a,window_end` DATE').includes('window_end'),
    'a comma inside a backticked DECLARE name does not declare window_end');

// Every DECLARE comes before the first other statement, and the script
// declares the two variables it uses.
const declaresFirst = (sqlText) => {
  const statements = splitStatements(sqlText);
  const words = statements.map((st) => st.split(/\s+/)[0].toUpperCase());
  const firstOther = words.findIndex((w) => w !== 'DECLARE');
  const lastDeclare = words.lastIndexOf('DECLARE');
  const declared = statements.flatMap(declaredNames);
  return lastDeclare >= 0 && (firstOther < 0 || lastDeclare < firstOther) &&
      declared.includes('window_end') && declared.includes('present');
};
els.promptInput.value = 'Show p95 LLM latency and time to first token by model';
els.promptForm.fire('submit');
els.btnShowSql.fire('click');
check(declaresFirst(els.sqlModalCode.textContent),
    `every DECLARE precedes other statements: ${
        statementWords(els.sqlModalCode.textContent).slice(0, 6).join(', ')}`);
// The check itself catches the old order, also when indented or lower-case.
{
  const oldOrder = [
    'DECLARE window_end DATE DEFAULT (SELECT 1);',
    'IF window_end IS NULL THEN', '  SET window_end = (SELECT 2);', 'END IF;',
    '  declare present ARRAY<STRING> DEFAULT (SELECT 3);', 'SELECT 4;',
  ].join('\n');
  check(!declaresFirst(oldOrder), 'an indented, lower-case late DECLARE is caught');
  // The splitter ignores ";" and "--" inside strings and identifiers, and
  // comments before the first statement.
  const okScript = [
    '/* header; with a semicolon */',
    'DECLARE present ARRAY<STRING> DEFAULT [\'a;b\', \'--\'];',
    'DECLARE window_end DATE DEFAULT (SELECT MAX(d) FROM `my-project.ds.agent--events`);',
    'IF window_end IS NULL THEN SET window_end = CURRENT_DATE(); END IF;',
    'SELECT 1;',
  ].join('\n');
  check(declaresFirst(okScript), `quoted ";" and "--" don't split statements: ${
      statementWords(okScript).join(', ')}`);
  check(JSON.stringify(statementWords(okScript)) ===
      JSON.stringify(['DECLARE', 'DECLARE', 'IF', 'END', 'SELECT']),
      `the splitter finds exactly the statements: ${statementWords(okScript)}`);
  // The late DECLARE sits on the same line as DEFAULT '--', so a helper that
  // drops everything after "--" (as the earlier one did) wrongly accepts it.
  const hiddenLate = [
    'DECLARE window_end DATE;',
    'DECLARE present STRING DEFAULT \'--\'; SELECT 1; DECLARE late INT64;',
  ].join('\n');
  check(!declaresFirst(hiddenLate), 'a DEFAULT of "--" does not hide a later DECLARE');
  // ";" in a backtick identifier, "#" comments, and triple-quoted strings
  // (with an escaped quote) don't split statements; several names in one
  // DECLARE, and backticked names, are read.
  const moreForms = [
    '# leading comment; with a semicolon',
    'DECLARE `window_end`, other_day DATE;',
    'DECLARE present STRING DEFAULT """a;b \\""" c;d""";',
    'SELECT * FROM `p.d.t;x`;  # trailing; comment',
  ].join('\n');
  check(JSON.stringify(statementWords(moreForms)) ===
      JSON.stringify(['DECLARE', 'DECLARE', 'SELECT']) && declaresFirst(moreForms),
      `backtick ";", "#" comments, escaped triple quotes, and multi-name DECLAREs: ${
          statementWords(moreForms)}`);
}

// ===== Follow-ups from issue #701 =====

// 1. A file keeps its CRs: the box shows LF, as a browser textarea does, but
// the import reads the file's own text. Editing the box uses the edit, and
// pasted text is read as shown.
{
  const crRow = (agent, msg) => ({timestamp: '2026-07-16T10:00:00Z',
    event_type: 'LLM_RESPONSE', agent, error_message: msg});
  // A CSV from elsewhere (no guard column) with a CR inside a quoted cell.
  importFile('timestamp,event_type,agent,error_message\r\n' +
      '2026-07-16T10:00:00Z,LLM_RESPONSE,file,"a;\rb"\r\n');
  els.btnExportCsv.fire('click');
  const fileRow = parseCsvRows(downloads[downloads.length - 1])[0];
  check(fileRow && fileRow.error_message === 'a;\rb',
      `a file import keeps a lone CR: ${JSON.stringify(fileRow && fileRow.error_message)}`);
  els.importFile.fire('change', {target: {files: [{text: JSON.stringify([crRow('x', 'y')])}]}});
  els.importText.value = JSON.stringify([crRow('edited', 'z')]);
  els.btnApplyImport.fire('click');
  els.btnExportCsv.fire('click');
  const editedRow = parseCsvRows(downloads[downloads.length - 1])[0];
  check(editedRow && editedRow.agent === 'edited', 'an edited box is imported as edited');

  // Clearing the box and pasting text that looks the same as the file (LF
  // instead of its CR) imports what was pasted, not the cached file text.
  const crFile = 'timestamp,event_type,agent,error_message\r\n' +
      '2026-07-16T10:00:00Z,LLM_RESPONSE,file,"a;\rb"\r\n';
  els.importFile.fire('change', {target: {files: [{text: crFile}], value: 'c.csv'}});
  els.importText.value = '';
  els.importText.fire('input');
  els.importText.value = crFile.replace(/\r\n?/g, '\n');
  els.importText.fire('input');
  els.btnApplyImport.fire('click');
  els.btnExportCsv.fire('click');
  const pastedRow = parseCsvRows(downloads[downloads.length - 1])[0];
  check(pastedRow && pastedRow.error_message === 'a;\nb',
      `a paste after a file imports the pasted text: ${
          JSON.stringify(pastedRow && pastedRow.error_message)}`);
  // Choosing a file clears the control, so the same file can be chosen again
  // after the box was edited, and that second choice imports the file.
  const target = {files: [{text: crFile}], value: 'c.csv'};
  els.importFile.fire('change', {target});
  check(target.value === '', 'the file control is cleared after reading');
  els.importText.value = 'edited';
  els.importText.fire('input');
  els.importFile.fire('change', {target: {files: [{text: crFile}], value: 'c.csv'}});
  els.btnApplyImport.fire('click');
  els.btnExportCsv.fire('click');
  const again = parseCsvRows(downloads[downloads.length - 1])[0];
  check(again && again.error_message === 'a;\rb',
      `choosing the same file again re-imports it: ${JSON.stringify(again && again.error_message)}`);

  // A change event with no file keeps the cached file text.
  els.importFile.fire('change', {target: {files: [{text: crFile}], value: 'c.csv'}});
  els.importFile.fire('change', {target: {files: [], value: ''}});
  els.btnApplyImport.fire('click');
  els.btnExportCsv.fire('click');
  const kept = parseCsvRows(downloads[downloads.length - 1])[0];
  check(kept && kept.error_message === 'a;\rb',
      `an empty file selection keeps the loaded file: ${JSON.stringify(kept && kept.error_message)}`);

  // While a file is still loading, Apply waits instead of importing the box,
  // and a slower earlier read can't overwrite a later file.
  const slowReaders = [];
  const RealReader = global.FileReader;
  global.FileReader = class {
    readAsText(file) {
      this.result = file.text;
      slowReaders.push(this);
    }
  };
  const statusBefore = els.importStatus.textContent;
  const otherFile = crFile.replace('file,', 'second,');
  els.importFile.fire('change', {target: {files: [{text: crFile}], value: 'a.csv'}});
  els.importFile.fire('change', {target: {files: [{text: otherFile}], value: 'b.csv'}});
  els.btnApplyImport.fire('click');
  check(/Still reading/.test(els.importStatus.textContent) &&
      els.importStatus.textContent !== statusBefore, 'Apply waits while a file is loading');
  slowReaders[1].onload();
  slowReaders[0].onload();  // The earlier read finishes last and is ignored.
  global.FileReader = RealReader;
  els.btnApplyImport.fire('click');
  els.btnExportCsv.fire('click');
  const latest = parseCsvRows(downloads[downloads.length - 1])[0];
  check(latest && latest.agent === 'second' && latest.error_message === 'a;\rb',
      `only the latest file read counts: ${JSON.stringify(latest && latest.agent)}`);

  // #768/#779/#781/#784: the import status always describes the current read.
  const pending = [];
  const statusText = () => els.importStatus.textContent;
  try {
    global.FileReader = class {
      readAsText(file) {
        this.result = file.text;
        pending.push(this);
      }
    };
    const choose = (text, name) =>
      els.importFile.fire('change', {target: {files: [{text}], value: name}});
    const typed = crFile.replace('file,', 'typed,');

    // An edit made while a read is pending wins over the stale read.
    choose(crFile, 'a.csv');
    els.importText.value = typed;
    els.importText.fire('input');
    pending[0].onload();  // Finishes after the edit and must be ignored.
    // The box reports CR and CRLF as LF, like a browser textarea.
    check(els.importText.value === typed.replace(/\r\n?/g, '\n'),
        'a stale read does not overwrite an edit');
    els.btnApplyImport.fire('click');
    els.btnExportCsv.fire('click');
    const row = parseCsvRows(downloads[downloads.length - 1])[0];
    check(row && row.agent === 'typed',
        `the edit is imported, not the stale file: ${JSON.stringify(row && row.agent)}`);

    // A failed latest read says so, and Load and refresh then imports the
    // previously loaded file.
    choose(otherFile, 'b.csv');
    pending[1].onload();
    choose(crFile, 'c.csv');
    pending[2].error = {message: 'permission denied'};
    pending[2].onerror();
    check(/Couldn't read that file \(permission denied\); the previously loaded text is still in the box/
        .test(statusText()), `a failed read reports it: ${statusText()}`);
    els.btnApplyImport.fire('click');
    check(!/Still reading/.test(statusText()), 'Apply does not wait after a failed read');
    els.btnExportCsv.fire('click');
    const afterError = parseCsvRows(downloads[downloads.length - 1])[0];
    check(afterError && afterError.agent === 'second',
        `after a failed read the previously loaded text is imported: ${
            JSON.stringify(afterError && afterError.agent)}`);

    // #784: with no Apply in between, a later read that works clears the
    // error that is showing.
    choose(crFile, 'c2.csv');
    pending[3].onerror();
    check(/Couldn't read that file/.test(statusText()), 'the read error is showing before the retry');
    choose(otherFile, 'b2.csv');
    pending[4].onload();
    check(!/Couldn't read that file/.test(statusText()) &&
        /Loaded the chosen file; Load and refresh imports it\./.test(statusText()),
        `a successful retry clears the read-error notice: ${statusText()}`);

    // Editing the box clears a read error too; with nothing loaded, a failed
    // read says the box is unchanged.
    els.importText.value = typed;
    els.importText.fire('input');
    choose(crFile, 'c3.csv');
    pending[5].onerror();
    check(/the box is unchanged\./.test(statusText()),
        `a failed read with nothing loaded says the box is unchanged: ${statusText()}`);
    els.importText.value = typed + ' ';
    els.importText.fire('input');
    check(statusText() === '', `editing the box clears the read error: ${statusText()}`);

    // "Still reading" from Load and refresh clears when the read finishes.
    choose(otherFile, 'b3.csv');
    els.btnApplyImport.fire('click');
    check(/Still reading/.test(statusText()), 'Apply waits while a file is loading');
    pending[6].onload();
    check(!/Still reading/.test(statusText()) && /Loaded the chosen file/.test(statusText()),
        `"Still reading" clears when the read finishes: ${statusText()}`);

    // An aborted read reports it; a read that only ends (onloadend) stops the wait.
    choose(crFile, 'd.csv');
    pending[7].onabort();
    check(/Couldn't read that file \(read aborted\)/.test(statusText()),
        `an aborted read reports it: ${statusText()}`);
    choose(crFile, 'd2.csv');
    pending[8].onloadend();
    els.btnApplyImport.fire('click');
    check(!/Still reading/.test(statusText()),
        'a read that ends without load or error does not leave Apply waiting');

    // Error and end events from an older read are ignored.
    choose(crFile, 'old.csv');
    choose(otherFile, 'new.csv');
    pending[9].onerror();
    pending[9].onloadend();
    check(!/Couldn't read that file/.test(statusText()), 'a stale read error is not reported');
    els.btnApplyImport.fire('click');
    check(/Still reading/.test(statusText()), 'a stale read end does not stop the wait');
    pending[10].onload();

    // readAsText throwing reports the failure and still clears the control.
    global.FileReader = class {
      readAsText() {
        throw new Error('not readable');
      }
    };
    const thrown = {files: [{text: crFile}], value: 'e.csv'};
    els.importFile.fire('change', {target: thrown});
    check(/Couldn't read that file \(not readable\)/.test(statusText()) &&
        thrown.value === '', 'a throwing read reports it and clears the control');
    els.btnApplyImport.fire('click');
    check(!/Still reading/.test(statusText()), 'Apply does not wait after a throwing read');
  } finally {
    global.FileReader = RealReader;
  }
}

if (failures.length) {
  console.error(`FAILED:\n- ${failures.join('\n- ')}`);
  process.exit(1);
}
console.log(`ok: ${prompts.length} prompts, ${ids.length} element ids`);
