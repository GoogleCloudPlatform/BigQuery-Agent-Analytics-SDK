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

export const PROJECT_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/;
export const DATASET_RE = /^[A-Za-z_][A-Za-z0-9_]{0,1023}$/;
export const TABLE_RE = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,1023}$/;

export const DEFAULT_DEMO_TABLE = Object.freeze({
  project: "test-project-0728-467323",
  dataset: "bqaa_fixture_adk_1_27_0",
  table: "agent_events",
  billingProject: "test-project-0728-467323",
  windowEndDate: "auto",
  lookbackDays: 90,
  useStorageApi: true,
});

export const PROFILE_META = Object.freeze({
  adk: Object.freeze({
    id: "adk",
    stem: "BQAA_Agent_Analytics",
    displayName: "BQAA Agent Analytics",
    bundleGlobal: "BQAA_PBIP_BUNDLE",
    expressionsKey:
      "BQAA_Agent_Analytics.SemanticModel/definition/expressions.tmdl",
    placeholder: "my-project.my_dataset.agent_events",
    eyebrow: "BigQuery Agent Analytics · Power BI Port",
  }),
  bqca: Object.freeze({
    id: "bqca",
    stem: "BQAA_BQCA_Analytics",
    displayName: "BQAA BQCA Analytics",
    bundleGlobal: "BQAA_BQCA_PBIP_BUNDLE",
    expressionsKey:
      "BQAA_BQCA_Analytics.SemanticModel/definition/expressions.tmdl",
    placeholder: "my-project.my_dataset.bqca_prompt_response_logs",
    eyebrow: "BigQuery Conversational Analytics (BQCA) · Power BI Port",
  }),
});

export function normalizeProfile(value) {
  return String(value ?? "").trim().toLowerCase() === "bqca" ? "bqca" : "adk";
}

export const BQCA_PREVIEW_PAGES = Object.freeze([
  {
    id: "token-consumption",
    title: "1. Token Consumption",
    caption:
      "Total, Input, Output, Thinking, and Cached token KPIs, Token Usage by Data Agent (Top 15), and Daily Token Usage (Input / Output / Thinking).",
    tiles: [
      { kind: "Scorecards (5)", title: "Token Breakdown KPIs", detail: "Total Tokens (with period-over-period change %), Input, Output, Thinking, and Cached Tokens." },
      { kind: "Bar Chart", title: "Token Usage by Data Agent", detail: "Top 15 BQCA data agents ranked by total tokens consumed." },
      { kind: "Column Chart", title: "Daily Token Usage (Input / Output / Thinking)", detail: "Multi-series daily column breakdown over the active UTC date window." },
    ],
  },
  {
    id: "data-agents-and-turns",
    title: "2. Data Agents & Turns",
    caption:
      "Active Data Agents, Total Turns, Completed Turns, Generated SQL Queries, Turns by Data Agent, and the Data Agent Volume, Latency & Errors table.",
    tiles: [
      { kind: "Scorecards (4)", title: "Agent & Turn Throughput", detail: "Active Data Agents, Total Turns (with change %), Completed Turns, and Generated SQL Queries." },
      { kind: "Bar Chart", title: "Turns by Data Agent", detail: "Top 15 data agents by distinct invocation turns." },
      { kind: "Table", title: "Data Agent Volume, Latency & Errors", detail: "Per-agent turns, average end-to-end turn latency (ms), total tokens, and 3-condition error events." },
    ],
  },
  {
    id: "llm-interactions",
    title: "3. LLM & Embeddings",
    caption:
      "LLM Responses, Avg LLM Call Latency, Avg Time to First Token, Suggested Columns Proposed, Tokens by Model Version, and Suggested Columns by Reason.",
    tiles: [
      { kind: "Scorecards (4)", title: "Model & Embedding KPIs", detail: "LLM Responses (with change %), Avg LLM Call Latency (ms), Avg TTFT (ms), and Suggested Columns Proposed." },
      { kind: "Bar Chart", title: "Tokens by Model Version", detail: "Top 15 model versions ranked by total tokens." },
      { kind: "Bar Chart", title: "Suggested Columns by Reason", detail: "Embedding suggestion column counts grouped by suggestion reason." },
    ],
  },
  {
    id: "user-and-persona-analytics",
    title: "4. User & Persona",
    caption:
      "Distinct Personas, Distinct User IDs, Distinct Conversations, Turns by Persona, and the Persona & Data Agent Activity breakdown table.",
    tiles: [
      { kind: "Scorecards (3)", title: "Adoption & Reach", detail: "Distinct Personas (with change %), Distinct User IDs, and Distinct Conversations." },
      { kind: "Bar Chart", title: "Turns by Persona", detail: "Top 15 user personas ranked by distinct turns." },
      { kind: "Table", title: "Persona & Data Agent Activity", detail: "Cross-tabulation of persona and data agent with turns, tokens, and average turn latency." },
    ],
  },
  {
    id: "latency-and-fast-path",
    title: "5. Latency & Fast-Path ROI",
    caption:
      "Avg End-to-End Turn Latency, Avg LLM Latency, Avg Event Latency, Fast-Path vs Standard NL2SQL split, and latency comparison by execution path.",
    tiles: [
      { kind: "Scorecards (3)", title: "Latency Benchmarks", detail: "Avg End-to-End Turn Latency (with change %), Avg LLM Latency (ms), and Avg Event Latency (ms)." },
      { kind: "Donut Chart", title: "Fast-Path vs Standard NL2SQL Turns", detail: "Turn volume share across fast_path and standard_nl2sql execution paths." },
      { kind: "Bar Chart", title: "Avg Turn Latency: Fast-Path vs Standard NL2SQL", detail: "Direct side-by-side latency comparison proving Fast-Path speedup." },
    ],
  },
  {
    id: "errors",
    title: "6. Errors (3-Condition)",
    caption:
      "3-condition BQCA Error Events (status=ERROR, non-empty error_message, or *_ERROR event_type), Distinct Error Signatures, and breakdowns by Event Type and Data Agent.",
    tiles: [
      { kind: "Scorecards (2)", title: "Error Volume & Uniqueness", detail: "Error Events (3-Condition, with change %) and Distinct Error Signatures." },
      { kind: "Bar Chart", title: "Error Events by BQCA Event Type", detail: "Errors grouped across the 9 allowed BQCA event types." },
      { kind: "Bar Chart", title: "Error Events by Data Agent", detail: "Top 15 data agents by 3-condition error count." },
    ],
  },
  {
    id: "prompt-response-sql-inspector",
    title: "7. Prompt & SQL Inspector",
    caption:
      "Event-level inspection table with timestamp, session, data agent, persona, event type, execution path, user prompt, extracted SQL, response summary, error, latency, and tokens — plus a hidden Prompt Details drill-through page.",
    tiles: [
      { kind: "Inspector Table", title: "Event-Level Prompt, Response & Extracted SQL", detail: "13-column event table sorted newest first by timestamp across all 5 synced slicers." },
      { kind: "Drill-Through Page", title: "Prompt Details (Hidden)", detail: "Right-click any data agent, persona, execution path, or date to inspect matching prompts and generated SQL." },
    ],
  },
]);

export const PREVIEW_PAGES = Object.freeze([
  {
    id: "token-consumption",
    title: "1. Token Consumption",
    caption:
      "Total Tokens scorecard, Token Consumption Over Time, Top 5 Users by Token Consumption, and Token Usage by Agent.",
    screenshot: "../screenshots/01-token-consumption.png",
  },
  {
    id: "agent-and-sessions",
    title: "2. Agent & Sessions",
    caption:
      "Total Traces, Trace Volume Over Time, Top 5 Users by Traces, Traces by Agent, Total Sessions, Session Volume Over Time, and Top 5 Agents by Sessions.",
    screenshot: "../screenshots/02-agent-and-sessions.png",
  },
  {
    id: "tool-usage",
    title: "3. Tool Usage",
    caption:
      "Tool Calls Over Time broken down by tool name, Tool Invocations (Top 10), and Tool Completions by Agent (Top 10).",
    screenshot: "../screenshots/03-tool-usage.png",
  },
  {
    id: "llm-interactions",
    title: "4. LLM Interactions",
    caption:
      "Total LLM Calls scorecard, LLM Call Volume Over Time, and Top 5 Agents by LLM Calls.",
    screenshot: "../screenshots/04-llm-interactions.png",
  },
  {
    id: "user-analytics",
    title: "5. User Analytics",
    caption:
      "Total Users scorecard, User Growth Over Time, Top 5 Users by Sessions, Top 5 Users by Events, and navigation to Latency.",
    screenshot: "../screenshots/05-user-analytics.png",
  },
  {
    id: "latency",
    title: "6. Latency",
    caption:
      "Average Tool & LLM Latency (ms), Tool & LLM Latency Over Time, and P50 / P75 / P90 / P99 percentile scorecards.",
    screenshot: "../screenshots/06-latency.png",
  },
  {
    id: "errors",
    title: "7. Errors",
    caption:
      "Tool Errors scorecard, Tool Errors Over Time, Top 5 Agents by Tool Errors, and Top 5 Tools by Errors.",
    screenshot: "../screenshots/07-errors.png",
  },
  {
    id: "trace-inspector",
    title: "8. Trace Inspector",
    caption:
      "Event-level inspection table (timestamp, event_type, agent, user_id, trace_id, span_id, status) sorted newest first.",
    screenshot: "../screenshots/08-trace-inspector.png",
  },
]);

const BIGQUERY_CONSOLE_HOSTS = new Set([
  "console.cloud.google.com",
  "pantheon.corp.google.com",
]);
const BIGQUERY_WORKSPACE_TABLE_RE = /!4m3!1s([^!]+)!2s([^!]+)!3s([^!]+)/g;
const BIGQUERY_WORKSPACE_TABLE_MARKER_RE = /!4m3(?=!|$)/g;
const BIGQUERY_WORKSPACE_DATASET_RE = /!3m2!1s[^!]+!2s[^!]+/;
const URL_SHAPED_RE = /^(?:[a-z][a-z0-9+.-]*:\/\/|https?:)/i;

const VALIDATION_MESSAGES = Object.freeze({
  project:
    "Use 6–30 lowercase letters, digits, or hyphens; start with a letter and end with a letter or digit.",
  dataset:
    "Start with a letter or underscore, then use only letters, digits, or underscores.",
  table:
    "Start with a letter, digit, or underscore, then use only letters, digits, underscores, or hyphens.",
  billingProject:
    "Use 6–30 lowercase letters, digits, or hyphens; start with a letter and end with a letter or digit.",
  windowEndDate:
    "Enter 'auto' or a valid calendar date in YYYY-MM-DD format.",
  lookbackDays:
    "Enter a whole number of days between 1 and 366.",
});

const SEGMENT_LABELS = Object.freeze({
  project: "Project",
  dataset: "Dataset",
  table: "Table",
});

export class ConfigurationError extends Error {
  constructor(field, message, segment = null) {
    super(message);
    this.name = "ConfigurationError";
    this.field = field;
    this.segment = segment;
  }
}

export function splitQualifiedTableId(value) {
  const normalized = String(value ?? "")
    .trim()
    .replace(/[;,]+$/, "")
    .replace(/^`(.*)`$/s, "$1")
    .replace(/^([^.:]+):/, "$1.");

  const parts = normalized.split(".");
  if (parts.length !== 3 || parts.some((part) => part.length === 0)) {
    return null;
  }
  const [project, dataset, table] = parts;
  return { project, dataset, table };
}

function extractBigQueryConsoleTableReference(value) {
  let url;
  try {
    url = new URL(String(value ?? "").trim());
  } catch {
    return null;
  }
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.port ||
    !BIGQUERY_CONSOLE_HOSTS.has(url.hostname) ||
    url.pathname !== "/bigquery"
  ) {
    return null;
  }
  const workspaceValues = url.searchParams.getAll("ws");
  if (workspaceValues.length !== 1) {
    return null;
  }
  const workspace = workspaceValues[0];
  const matches = [...workspace.matchAll(BIGQUERY_WORKSPACE_TABLE_RE)];
  if (matches.length === 0) {
    return null;
  }
  const markerStarts = workspace.match(BIGQUERY_WORKSPACE_TABLE_MARKER_RE);
  if ((markerStarts?.length ?? 0) !== matches.length) {
    return null;
  }
  if (BIGQUERY_WORKSPACE_DATASET_RE.test(workspace)) {
    return null;
  }
  const tables = new Map();
  for (const [, project, dataset, table] of matches) {
    tables.set(`${project}.${dataset}.${table}`, { project, dataset, table });
  }
  if (tables.size !== 1) {
    return null;
  }
  return tables.values().next().value;
}

function validateParsedTableSegments(parsed) {
  const rules = [
    ["project", PROJECT_RE],
    ["dataset", DATASET_RE],
    ["table", TABLE_RE],
  ];
  for (const [segment, pattern] of rules) {
    if (!pattern.test(parsed[segment])) {
      throw new ConfigurationError(
        "tableId",
        `${SEGMENT_LABELS[segment]} segment: ${VALIDATION_MESSAGES[segment]}`,
        segment,
      );
    }
  }
  return Object.freeze({
    project: parsed.project,
    dataset: parsed.dataset,
    table: parsed.table,
  });
}

export function validateQualifiedTableId(value) {
  const trimmed = String(value ?? "").trim();
  if (!trimmed) {
    throw new ConfigurationError(
      "tableId",
      "Enter the fully qualified BQAA table ID as project.dataset.table.",
    );
  }
  if (URL_SHAPED_RE.test(trimmed)) {
    const parsed = extractBigQueryConsoleTableReference(trimmed);
    if (!parsed) {
      throw new ConfigurationError(
        "tableId",
        "That link does not clearly name a single BigQuery table. Paste project.dataset.table instead.",
      );
    }
    return validateParsedTableSegments(parsed);
  }
  const parsed = splitQualifiedTableId(trimmed);
  if (!parsed) {
    throw new ConfigurationError(
      "tableId",
      "Enter the fully qualified ID as project.dataset.table — exactly three dot-separated segments.",
    );
  }
  return validateParsedTableSegments(parsed);
}

export function validateWindowEndDate(value) {
  const raw = String(value ?? "auto").trim();
  if (!raw || raw.toLowerCase() === "auto") {
    return "auto";
  }
  if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    throw new ConfigurationError(
      "windowEndDate",
      VALIDATION_MESSAGES.windowEndDate,
    );
  }
  const [y, m, d] = raw.split("-").map((part) => Number(part));
  const dt = new Date(Date.UTC(y, m - 1, d));
  if (
    dt.getUTCFullYear() !== y ||
    dt.getUTCMonth() + 1 !== m ||
    dt.getUTCDate() !== d
  ) {
    throw new ConfigurationError(
      "windowEndDate",
      VALIDATION_MESSAGES.windowEndDate,
    );
  }
  return raw;
}

export function validateLookbackDays(value) {
  if (value === undefined || value === null || String(value).trim() === "") {
    return 90;
  }
  const num = Number(String(value).trim());
  if (!Number.isInteger(num) || num < 1 || num > 366) {
    throw new ConfigurationError(
      "lookbackDays",
      VALIDATION_MESSAGES.lookbackDays,
    );
  }
  return num;
}

export function validatePowerBIConfig(input) {
  let project = String(input?.project ?? "").trim();
  let dataset = String(input?.dataset ?? "").trim();
  let table = String(input?.table ?? "").trim();

  if (input?.tableId !== undefined && (!project || !dataset || !table)) {
    const parsed = validateQualifiedTableId(input.tableId);
    project = parsed.project;
    dataset = parsed.dataset;
    table = parsed.table;
  } else {
    validateParsedTableSegments({ project, dataset, table });
  }

  const billingRaw = String(input?.billingProject ?? "").trim() || project;
  if (!PROJECT_RE.test(billingRaw)) {
    throw new ConfigurationError(
      "billingProject",
      VALIDATION_MESSAGES.billingProject,
    );
  }

  const windowEndDate = validateWindowEndDate(input?.windowEndDate ?? "auto");
  const lookbackDays = validateLookbackDays(input?.lookbackDays ?? 90);
  const useStorageApi =
    input?.useStorageApi === undefined
      ? true
      : Boolean(
          input.useStorageApi === true ||
            String(input.useStorageApi).toLowerCase() === "true",
        );

  const validated = {
    project,
    dataset,
    table,
    billingProject: billingRaw,
    windowEndDate,
    lookbackDays,
    useStorageApi,
  };
  if (input?.profile !== undefined) {
    validated.profile = normalizeProfile(input.profile);
  }
  return Object.freeze(validated);
}

export function rewriteExpressionsTmdl(exprText, config) {
  const valid = validatePowerBIConfig(config);
  const replacements = [
    ["BQAA_ProjectId", `"${valid.project}"`],
    ["BQAA_DatasetId", `"${valid.dataset}"`],
    ["BQAA_TableId", `"${valid.table}"`],
    ["BQAA_BillingProjectId", `"${valid.billingProject}"`],
    ["BQAA_WindowEndDate", `"${valid.windowEndDate}"`],
    ["BQAA_LookbackDays", String(valid.lookbackDays)],
    ["BQAA_UseStorageApi", valid.useStorageApi ? "true" : "false"],
  ];

  // A file-start UTF-8 byte-order mark is an encoding signature, not text.
  // Drop exactly one, and use the result for both the count and the rewrite:
  // otherwise the mark hides a first-line declaration from the count, and a
  // clean file that starts with one would miss the anchored rewrite.
  let updated = String(exprText).replace(/^\uFEFF/, "");
  // Pre-pass: count every declaration header independently of the right-hand
  // side and metadata, so a metadata-free duplicate (e.g.
  // `expression BQAA_ProjectId = "stale"`) is caught before the annotated
  // rewrite runs.  TMDL comment lines are skipped.  Lines are split on the
  // same separators as Python's str.splitlines(), so a declaration after a
  // lone CR (which buildPkZip turns into a line break) is not mistaken for
  // the tail of a preceding comment line.
  const nonCommentText = updated
    .split(/\r\n|[\n\v\f\r\x1c-\x1e\x85\u2028\u2029]/)
    .filter((ln) => !ln.trimStart().startsWith("///") && !ln.trimStart().startsWith("//"))
    .join("\n");
  // Semantic-model object names are case-insensitive, so a declaration whose
  // name differs only in case, width or another compatibility form
  // (`bqaa_projectid`, `'BQAA_PROJECTID'`, fullwidth letters) is a duplicate
  // of the canonical one.  NFKC plus lower-casing folds those forms exactly
  // as generate_pbip.py does; the regex `i` flag would not match Python's
  // IGNORECASE, which also folds some non-ASCII letters.
  const folded = nonCommentText.normalize("NFKC").toLowerCase();
  for (const [paramName] of replacements) {
    const foldedName = paramName.toLowerCase();
    const declRe = new RegExp(
      `^[ \\t]*expression[ \\t]+(?:'${foldedName}'|${foldedName})[ \\t]*=`,
      "gm",
    );
    const declCount = Array.from(folded.matchAll(declRe)).length;
    if (declCount !== 1) {
      throw new Error(
        `Expected exactly 1 declaration for ${paramName} in expressions.tmdl, found ${declCount}`,
      );
    }
  }
  for (const [paramName, literalVal] of replacements) {
    // Count every declaration first: a missing or duplicated one means the
    // bundled source is malformed, and rewriting only the first match would
    // ship a project whose second declaration keeps a stale default.
    const re = new RegExp(
      `^(expression ${paramName} = ).*?( meta \\[IsParameterQuery=true, .*\\])$`,
      "gm",
    );
    const count = Array.from(updated.matchAll(re)).length;
    if (count !== 1) {
      throw new Error(
        `Expected exactly 1 declaration for ${paramName} in expressions.tmdl, found ${count}`,
      );
    }
    updated = updated.replace(
      re,
      (_match, head, tail) => `${head}${literalVal}${tail}`,
    );
  }
  return updated;
}

export function buildCustomPbipBundle(bundle, config, profile = undefined) {
  if (!bundle || typeof bundle !== "object") {
    throw new Error("PBIP bundle is not loaded.");
  }
  const valid = validatePowerBIConfig(config);
  const resolvedProfile =
    profile !== undefined
      ? normalizeProfile(profile)
      : valid.profile !== undefined
        ? valid.profile
        : PROFILE_META.bqca.expressionsKey in bundle &&
            !(PROFILE_META.adk.expressionsKey in bundle)
          ? "bqca"
          : "adk";
  const exprKey = PROFILE_META[resolvedProfile].expressionsKey;
  if (!(exprKey in bundle)) {
    throw new Error(`Missing ${exprKey} in PBIP bundle.`);
  }
  const custom = { ...bundle };
  custom[exprKey] = rewriteExpressionsTmdl(bundle[exprKey], valid);
  return custom;
}

// IEEE 802.3 CRC-32 lookup table.
const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let k = 0; k < 8; k += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[i] = c >>> 0;
  }
  return table;
})();

export function crc32(bytes) {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.length; i += 1) {
    crc = CRC32_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

// Pure-JS PKZIP archive builder (STORE method 0, deterministic 2026-01-01 timestamp).
export function buildPkZip(fileMap, rootPrefix = "BQAA_Agent_Analytics") {
  const encoder = new TextEncoder();
  const keys = Object.keys(fileMap).sort();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  // DOS date for 2026-01-01 00:00:00: ((2026 - 1980) << 9) | (1 << 5) | 1 = 0x5c21
  const dosTime = 0x0000;
  const dosDate = 0x5c21;
  const utf8Flag = 0x0800;

  for (const relPath of keys) {
    const cleanRel = relPath.replace(/^\/+/, "");
    const fullName = rootPrefix ? `${rootPrefix}/${cleanRel}` : cleanRel;
    const nameBytes = encoder.encode(fullName);
    const normalizedText = String(fileMap[relPath])
      .replace(/\r\n/g, "\n")
      .replace(/\r/g, "\n");
    const dataBytes = encoder.encode(normalizedText);
    const crc = crc32(dataBytes);
    const size = dataBytes.length;

    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true); // Local file header signature
    lv.setUint16(4, 20, true); // Version needed to extract (2.0)
    lv.setUint16(6, utf8Flag, true); // General purpose bit flag (UTF-8)
    lv.setUint16(8, 0, true); // Compression method (0 = STORE)
    lv.setUint16(10, dosTime, true);
    lv.setUint16(12, dosDate, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, size, true);
    lv.setUint32(22, size, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    localHeader.set(nameBytes, 30);

    localParts.push(localHeader, dataBytes);

    const centralHeader = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(centralHeader.buffer);
    cv.setUint32(0, 0x02014b50, true); // Central directory file header signature
    cv.setUint16(4, 20, true); // Version made by
    cv.setUint16(6, 20, true); // Version needed to extract
    cv.setUint16(8, utf8Flag, true);
    cv.setUint16(10, 0, true); // STORE
    cv.setUint16(12, dosTime, true);
    cv.setUint16(14, dosDate, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, size, true);
    cv.setUint32(24, size, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, (0o644 << 16) >>> 0, true);
    cv.setUint32(42, offset, true);
    centralHeader.set(nameBytes, 46);

    centralParts.push(centralHeader);
    offset += localHeader.length + dataBytes.length;
  }

  let centralSize = 0;
  for (const part of centralParts) {
    centralSize += part.length;
  }

  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true); // End of central directory signature
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, keys.length, true);
  ev.setUint16(10, keys.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  const totalSize = offset + centralSize + eocd.length;
  const out = new Uint8Array(totalSize);
  let pos = 0;
  for (const part of localParts) {
    out.set(part, pos);
    pos += part.length;
  }
  for (const part of centralParts) {
    out.set(part, pos);
    pos += part.length;
  }
  out.set(eocd, pos);
  return out;
}

export function buildSetupUrl(input, pageUrl) {
  const valid = validatePowerBIConfig(input);
  const profile = normalizeProfile(valid.profile);
  const url = new URL(pageUrl);
  const params = new URLSearchParams();
  if (profile === "bqca") {
    params.set("profile", "bqca");
  }
  params.set("project", valid.project);
  params.set("dataset", valid.dataset);
  params.set("table", valid.table);
  if (valid.billingProject !== valid.project) {
    params.set("billingProject", valid.billingProject);
  }
  if (valid.windowEndDate !== "auto") {
    params.set("windowEndDate", valid.windowEndDate);
  }
  if (valid.lookbackDays !== 90) {
    params.set("lookbackDays", String(valid.lookbackDays));
  }
  if (!valid.useStorageApi) {
    params.set("useStorageApi", "false");
  }
  // The configuration travels in the URL fragment: browsers never send the
  // fragment to the server, so a shared setup link keeps the project, dataset,
  // and table IDs on the client.  The query string is cleared for new links.
  url.search = "";
  url.hash = params.toString();
  return url.toString();
}

export function buildCliZipCommand(input) {
  const valid = validatePowerBIConfig(input);
  const profile = normalizeProfile(valid.profile);
  const meta = PROFILE_META[profile];
  const args = [
    "python dashboards/power_bi/tools/generate_pbip.py",
    `--output-zip ${meta.stem}_${valid.project}_${valid.dataset}_${valid.table}.zip`,
  ];
  if (profile === "bqca") {
    args.push("--profile bqca");
  }
  args.push(
    `--project ${valid.project}`,
    `--dataset ${valid.dataset}`,
    `--table ${valid.table}`,
  );
  if (valid.billingProject !== valid.project) {
    args.push(`--billing-project ${valid.billingProject}`);
  }
  if (valid.windowEndDate !== "auto") {
    args.push(`--window-end ${valid.windowEndDate}`);
  }
  if (valid.lookbackDays !== 90) {
    args.push(`--lookback-days ${valid.lookbackDays}`);
  }
  if (!valid.useStorageApi) {
    args.push("--use-storage-api false");
  }
  return args.join(" ");
}

export function buildFabricDeployCommand(input) {
  const valid = validatePowerBIConfig(input);
  const profile = normalizeProfile(valid.profile);
  const meta = PROFILE_META[profile];
  const args = [
    "python dashboards/power_bi/tools/deploy_fabric.py",
    "--workspace-id <WORKSPACE_GUID>",
    "--token-file /path/to/fabric.token",
    `--project-dir ./${meta.stem}`,
  ];
  if (profile === "bqca") {
    args.push("--profile bqca");
  }
  args.push(`--display-name "${meta.displayName}"`);
  return args.join(" ");
}

export function initPowerBIConfigurator(doc = globalThis.document) {
  if (!doc) {
    return;
  }
  const form = doc.getElementById("configurator");
  if (!form) {
    return;
  }
  const tableInput = doc.getElementById("table-id");
  const billingInput = doc.getElementById("billing-project");
  const windowEndInput = doc.getElementById("window-end-date");
  const lookbackInput = doc.getElementById("lookback-days");
  const storageApiInput = doc.getElementById("use-storage-api");
  const demoPresetBtn = doc.getElementById("use-demo-fixture");
  const demoPresetRow = doc.getElementById("demo-preset-row");
  const bqcaTableHint = doc.getElementById("bqca-table-hint");
  const profileAdkBtn = doc.getElementById("profile-adk");
  const profileBqcaBtn = doc.getElementById("profile-bqca");
  const heroEyebrow = doc.getElementById("hero-eyebrow");
  const factsAdk = doc.getElementById("facts-adk");
  const factsBqca = doc.getElementById("facts-bqca");
  const cardIntroAdk = doc.getElementById("card-intro-adk");
  const cardIntroBqca = doc.getElementById("card-intro-bqca");
  const previewAdk = doc.getElementById("preview-adk");
  const previewBqca = doc.getElementById("preview-bqca");
  const downloadBtn = doc.getElementById("download-pbip");
  const copyLinkBtn = doc.getElementById("copy-link");
  const statusEl = doc.getElementById("form-status");
  const cliZipCode = doc.getElementById("cli-zip-cmd");
  const fabricDeployCode = doc.getElementById("fabric-deploy-cmd");
  const stepPbipFile = doc.getElementById("step-pbip-file");
  const stepModelDir = doc.getElementById("step-model-dir");
  const stepReportDir = doc.getElementById("step-report-dir");
  const stepOpenPbipFile = doc.getElementById("step-open-pbip-file");

  let activeProfile = "adk";

  const fieldErrors = {
    tableId: doc.getElementById("table-id-error"),
    billingProject: doc.getElementById("billing-project-error"),
    windowEndDate: doc.getElementById("window-end-date-error"),
    lookbackDays: doc.getElementById("lookback-days-error"),
  };
  const fieldInputs = {
    tableId: tableInput,
    billingProject: billingInput,
    windowEndDate: windowEndInput,
    lookbackDays: lookbackInput,
  };

  function clearErrors() {
    for (const [key, errEl] of Object.entries(fieldErrors)) {
      if (errEl) {
        errEl.textContent = "";
      }
      if (fieldInputs[key]) {
        fieldInputs[key].removeAttribute("aria-invalid");
      }
    }
  }

  function currentRawInput() {
    return {
      profile: activeProfile,
      tableId: tableInput?.value ?? "",
      billingProject: billingInput?.value ?? "",
      windowEndDate: windowEndInput?.value || "auto",
      lookbackDays: lookbackInput?.value || 90,
      useStorageApi: storageApiInput ? storageApiInput.checked : true,
    };
  }

  function applyProfileUi(nextProfile) {
    const prevProfile = activeProfile;
    activeProfile = normalizeProfile(nextProfile);
    const meta = PROFILE_META[activeProfile];
    const isBqca = activeProfile === "bqca";
    const adkDemoTableId = `${DEFAULT_DEMO_TABLE.project}.${DEFAULT_DEMO_TABLE.dataset}.${DEFAULT_DEMO_TABLE.table}`;
    if (
      isBqca &&
      prevProfile !== "bqca" &&
      tableInput &&
      tableInput.value.trim() === adkDemoTableId
    ) {
      // Do not carry the ADK demo table ID over when switching to BQCA.
      tableInput.value = "";
    }
    if (profileAdkBtn) {
      profileAdkBtn.setAttribute("aria-pressed", isBqca ? "false" : "true");
    }
    if (profileBqcaBtn) {
      profileBqcaBtn.setAttribute("aria-pressed", isBqca ? "true" : "false");
    }
    if (heroEyebrow) {
      heroEyebrow.textContent = meta.eyebrow;
    }
    if (factsAdk) {
      factsAdk.hidden = isBqca;
    }
    if (factsBqca) {
      factsBqca.hidden = !isBqca;
    }
    if (cardIntroAdk) {
      cardIntroAdk.hidden = isBqca;
    }
    if (cardIntroBqca) {
      cardIntroBqca.hidden = !isBqca;
    }
    if (demoPresetRow) {
      demoPresetRow.hidden = isBqca;
    }
    if (bqcaTableHint) {
      bqcaTableHint.hidden = !isBqca;
    }
    if (previewAdk) {
      previewAdk.hidden = isBqca;
    }
    if (previewBqca) {
      previewBqca.hidden = !isBqca;
    }
    if (tableInput) {
      tableInput.placeholder = meta.placeholder;
    }
    if (stepPbipFile) {
      stepPbipFile.textContent = `${meta.stem}.pbip`;
    }
    if (stepModelDir) {
      stepModelDir.textContent = `${meta.stem}.SemanticModel/`;
    }
    if (stepReportDir) {
      stepReportDir.textContent = `${meta.stem}.Report/`;
    }
    if (stepOpenPbipFile) {
      stepOpenPbipFile.textContent = `${meta.stem}.pbip`;
    }
  }

  function activeBundle() {
    const meta = PROFILE_META[activeProfile];
    return globalThis.window?.[meta.bundleGlobal];
  }

  function renderPlaceholderCommands() {
    const placeholderCfg = {
      profile: activeProfile,
      project:
        activeProfile === "bqca"
          ? "my-gcp-project"
          : DEFAULT_DEMO_TABLE.project,
      dataset:
        activeProfile === "bqca"
          ? "my_bqca_dataset"
          : DEFAULT_DEMO_TABLE.dataset,
      table:
        activeProfile === "bqca"
          ? "bqca_prompt_response_logs"
          : DEFAULT_DEMO_TABLE.table,
    };
    if (cliZipCode) {
      cliZipCode.textContent = buildCliZipCommand(placeholderCfg);
    }
    if (fabricDeployCode) {
      fabricDeployCode.textContent = buildFabricDeployCommand(placeholderCfg);
    }
  }

  function refreshState() {
    clearErrors();
    const raw = currentRawInput();
    const meta = PROFILE_META[activeProfile];
    if (!String(raw.tableId).trim()) {
      if (downloadBtn) {
        downloadBtn.disabled = true;
      }
      if (statusEl) {
        statusEl.dataset.kind = "";
        statusEl.textContent =
          activeProfile === "bqca"
            ? "Enter your BQCA project.dataset.table ID above (for example project.dataset.bqca_prompt_response_logs)."
            : "Enter your project.dataset.table ID or click 'Use public demo fixture' above.";
      }
      renderPlaceholderCommands();
      return null;
    }
    try {
      const valid = validatePowerBIConfig(raw);
      const validWithProfile = { ...valid, profile: activeProfile };
      if (downloadBtn) {
        downloadBtn.disabled = false;
      }
      if (statusEl) {
        const fileCount = Object.keys(activeBundle() ?? {}).length;
        const filesNote = fileCount ? ` (${fileCount} files)` : "";
        statusEl.dataset.kind = "ready";
        statusEl.textContent = `Ready to package ${meta.stem}_${valid.project}_${valid.dataset}_${valid.table}.zip${filesNote}.`;
      }
      if (cliZipCode) {
        cliZipCode.textContent = buildCliZipCommand(validWithProfile);
      }
      if (fabricDeployCode) {
        fabricDeployCode.textContent = buildFabricDeployCommand(validWithProfile);
      }
      return valid;
    } catch (err) {
      if (downloadBtn) {
        downloadBtn.disabled = true;
      }
      renderPlaceholderCommands();
      const field = err instanceof ConfigurationError ? err.field : "tableId";
      if (fieldErrors[field]) {
        fieldErrors[field].textContent = err.message;
      }
      if (fieldInputs[field]) {
        fieldInputs[field].setAttribute("aria-invalid", "true");
      }
      if (statusEl) {
        statusEl.dataset.kind = "error";
        statusEl.textContent = err.message;
      }
      return null;
    }
  }

  // Hydrate from the URL fragment (a setup link) if present.  Only the
  // fragment is read: the query string is sent to the host, so setup links
  // never carry configuration there.
  try {
    const params = new URLSearchParams(
      String(globalThis.location?.hash ?? "").replace(/^#/, ""),
    );
    if (params.get("profile")) {
      applyProfileUi(params.get("profile"));
    }
    const p = params.get("project");
    const d = params.get("dataset");
    const t = params.get("table");
    if (p && d && t && tableInput) {
      tableInput.value = `${p}.${d}.${t}`;
    } else if (params.get("tableId") && tableInput) {
      tableInput.value = params.get("tableId");
    }
    if (params.get("billingProject") && billingInput) {
      billingInput.value = params.get("billingProject");
    }
    if (params.get("windowEndDate") && windowEndInput) {
      windowEndInput.value = params.get("windowEndDate");
    }
    if (params.get("lookbackDays") && lookbackInput) {
      lookbackInput.value = params.get("lookbackDays");
    }
    if (params.get("useStorageApi") === "false" && storageApiInput) {
      storageApiInput.checked = false;
    }
  } catch {
    // Ignore a malformed fragment.
  }

  if (profileAdkBtn) {
    profileAdkBtn.addEventListener("click", () => {
      applyProfileUi("adk");
      refreshState();
    });
  }
  if (profileBqcaBtn) {
    profileBqcaBtn.addEventListener("click", () => {
      applyProfileUi("bqca");
      refreshState();
    });
  }

  for (const el of [
    tableInput,
    billingInput,
    windowEndInput,
    lookbackInput,
    storageApiInput,
  ]) {
    if (el) {
      el.addEventListener("input", refreshState);
      el.addEventListener("change", refreshState);
    }
  }

  if (demoPresetBtn && tableInput) {
    demoPresetBtn.addEventListener("click", () => {
      applyProfileUi("adk");
      tableInput.value = `${DEFAULT_DEMO_TABLE.project}.${DEFAULT_DEMO_TABLE.dataset}.${DEFAULT_DEMO_TABLE.table}`;
      if (billingInput) {
        billingInput.value = "";
      }
      if (windowEndInput) {
        windowEndInput.value = "auto";
      }
      if (lookbackInput) {
        lookbackInput.value = "90";
      }
      if (storageApiInput) {
        storageApiInput.checked = true;
      }
      refreshState();
    });
  }

  if (downloadBtn) {
    downloadBtn.addEventListener("click", () => {
      const valid = refreshState();
      if (!valid) {
        return;
      }
      try {
        const meta = PROFILE_META[activeProfile];
        const bundle = activeBundle();
        const customFiles = buildCustomPbipBundle(bundle, valid, activeProfile);
        const zipBytes = buildPkZip(customFiles, meta.stem);
        const blob = new Blob([zipBytes], { type: "application/zip" });
        const blobUrl = URL.createObjectURL(blob);
        const a = doc.createElement("a");
        a.href = blobUrl;
        a.download = `${meta.stem}_${valid.project}_${valid.dataset}_${valid.table}.zip`;
        doc.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(blobUrl), 2000);
        if (statusEl) {
          statusEl.dataset.kind = "ready";
          statusEl.textContent = `Downloaded ${a.download} (${Object.keys(customFiles).length} files).`;
        }
      } catch (err) {
        if (statusEl) {
          statusEl.dataset.kind = "error";
          statusEl.textContent = err.message;
        }
      }
    });
  }

  if (copyLinkBtn) {
    copyLinkBtn.addEventListener("click", async () => {
      const valid = refreshState();
      if (!valid) {
        return;
      }
      const setupUrl = buildSetupUrl(
        { ...valid, profile: activeProfile },
        globalThis.location.href,
      );
      if (globalThis.navigator?.clipboard?.writeText) {
        await globalThis.navigator.clipboard.writeText(setupUrl);
        if (statusEl) {
          statusEl.dataset.kind = "ready";
          statusEl.textContent =
            "Copied shareable Power BI setup link to clipboard. Its settings sit after the # in the address, which browsers never send to a server.";
        }
      }
    });
  }

  // Interactive 8-page ADK preview tabs.
  const tabContainer = doc.getElementById("preview-page-tabs");
  const previewImg = doc.getElementById("preview-screenshot");
  const previewCaption = doc.getElementById("preview-caption");
  if (tabContainer && previewImg && previewCaption) {
    PREVIEW_PAGES.forEach((page, idx) => {
      const btn = doc.createElement("button");
      btn.type = "button";
      btn.className = "page-tab";
      btn.role = "tab";
      btn.setAttribute("aria-selected", idx === 0 ? "true" : "false");
      btn.dataset.pageId = page.id;
      btn.textContent = page.title;
      btn.addEventListener("click", () => {
        for (const child of tabContainer.querySelectorAll(".page-tab")) {
          child.setAttribute("aria-selected", "false");
        }
        btn.setAttribute("aria-selected", "true");
        previewImg.src = page.screenshot;
        previewImg.alt = `${page.title} — Power BI dashboard preview`;
        previewCaption.textContent = page.caption;
      });
      tabContainer.appendChild(btn);
    });
  }

  // Interactive 7-page BQCA guide tabs.
  const bqcaTabContainer = doc.getElementById("bqca-page-tabs");
  const bqcaCaption = doc.getElementById("bqca-preview-caption");
  const bqcaGrid = doc.getElementById("bqca-page-grid");
  function renderBqcaPage(page) {
    if (bqcaCaption) {
      bqcaCaption.textContent = page.caption;
    }
    if (!bqcaGrid) {
      return;
    }
    bqcaGrid.textContent = "";
    for (const tile of page.tiles) {
      const card = doc.createElement("article");
      card.className = "bqca-tile";
      const kind = doc.createElement("div");
      kind.className = "bqca-tile-kind";
      kind.textContent = tile.kind;
      const title = doc.createElement("h3");
      title.className = "bqca-tile-title";
      title.textContent = tile.title;
      const detail = doc.createElement("p");
      detail.className = "bqca-tile-detail";
      detail.textContent = tile.detail;
      card.appendChild(kind);
      card.appendChild(title);
      card.appendChild(detail);
      bqcaGrid.appendChild(card);
    }
  }
  if (bqcaTabContainer && bqcaGrid) {
    BQCA_PREVIEW_PAGES.forEach((page, idx) => {
      const btn = doc.createElement("button");
      btn.type = "button";
      btn.className = "page-tab";
      btn.role = "tab";
      btn.setAttribute("aria-selected", idx === 0 ? "true" : "false");
      btn.dataset.pageId = page.id;
      btn.textContent = page.title;
      btn.addEventListener("click", () => {
        for (const child of bqcaTabContainer.querySelectorAll(".page-tab")) {
          child.setAttribute("aria-selected", "false");
        }
        btn.setAttribute("aria-selected", "true");
        renderBqcaPage(page);
      });
      bqcaTabContainer.appendChild(btn);
    });
    renderBqcaPage(BQCA_PREVIEW_PAGES[0]);
  }

  refreshState();
}

if (typeof globalThis.window !== "undefined") {
  globalThis.window.BQAAPowerBIConfigurator = Object.freeze({
    PROJECT_RE,
    DATASET_RE,
    TABLE_RE,
    DEFAULT_DEMO_TABLE,
    PROFILE_META,
    normalizeProfile,
    PREVIEW_PAGES,
    BQCA_PREVIEW_PAGES,
    ConfigurationError,
    splitQualifiedTableId,
    validateQualifiedTableId,
    validateWindowEndDate,
    validateLookbackDays,
    validatePowerBIConfig,
    rewriteExpressionsTmdl,
    buildCustomPbipBundle,
    crc32,
    buildPkZip,
    buildSetupUrl,
    buildCliZipCommand,
    buildFabricDeployCommand,
    initPowerBIConfigurator,
  });
  if (globalThis.document?.readyState === "loading") {
    globalThis.document.addEventListener("DOMContentLoaded", () =>
      initPowerBIConfigurator(),
    );
  } else {
    initPowerBIConfigurator();
  }
}
