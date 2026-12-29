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

// Build output verification for the single-file dist/mcp-app.html bundle.
// Catches bundler/inliner regressions (such as Vite 8 hex-suffixed
// __VITE_PRELOAD__<hash> markers corrupted into invalid `void 0<hash>` tokens
// by vite-plugin-singlefile) before they break browser startup.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { stripPreloadMarkers } from "../vite.config.ts";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const bundlePath = path.join(root, "dist", "mcp-app.html");

test("the scope note can wrap at any width", () => {
  const css = fs.readFileSync(path.join(root, "src", "styles.css"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "");
  const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)];
  const scope = rules.find(([, selector]) => selector.trim() === ".scope-note")?.[2] ?? "";
  assert.match(scope, /flex-wrap:\s*wrap;/);
  assert.match(scope, /overflow-wrap:\s*anywhere;/);
  assert.match(scope, /(?:^|;)\s*white-space:\s*normal;/);
  // Values that still let the note wrap. Anything else, including inherit and unset, fails.
  const wrappingValues = new Map([
    ["white-space", /^(?:normal|pre-wrap|pre-line|break-spaces)$/i],
    ["text-wrap", /^(?:wrap|balance|pretty|stable)$/i],
    ["text-wrap-mode", /^wrap$/i],
    ["flex-wrap", /^(?:wrap|wrap-reverse)$/i],
    ["flex-flow", /^(?:(?:row|column)(?:-reverse)?\s+)?wrap(?:-reverse)?$|^wrap(?:-reverse)?\s+(?:row|column)(?:-reverse)?$/i],
    ["overflow-wrap", /^anywhere$/i],
    ["word-wrap", /^anywhere$/i],
    ["overflow", /^(?:visible|auto|scroll)(?:\s+(?:visible|auto|scroll))?$/i],
    ["overflow-x", /^(?:visible|auto|scroll)$/i],
    ["overflow-inline", /^(?:visible|auto|scroll)$/i],
    // Even initial resets flex-wrap to nowrap and overflow-wrap to normal.
    ["all", /(?!)/],
  ]);
  for (const [, selector, rule] of rules) {
    // Keep attribute-only compounds in place while hiding punctuation in attribute values.
    let subject = selector.replace(/\[(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\\.|[^\]"'\\])*\]/g, "[]");
    // Only :has() and an un-nested :not() can hide the note from the subject check.
    while (/\([^()]*\)/.test(subject)) {
      subject = subject.replace(/(::?[\w-]+)?\(([^()]*)\)/g, (_, pseudo = "", args) => {
        const nestedNote = args.includes("@note");
        const hasNote = nestedNote || /[.#]scope-note(?![\w-])/i.test(args);
        if (hasNote) assert.ok(!nestedNote && /^:(?:has|not)$/i.test(pseudo), selector.trim());
        // Let an outer function see a nested note and keep pseudo-elements recognizable.
        return pseudo + (hasNote ? "@note" : "");
      });
    }
    // Match the scope note itself and skip pseudo-elements.
    if (/[.#]scope-note(?![\w-])(?:(?!::|:(?:before|after|first-line|first-letter)(?![\w-]))[^,\s>+~])*(?=\s*(?:,|$))/i.test(subject)) {
      for (const [, property, value] of rule.matchAll(/(?:^|;)\s*([\w-]+)\s*:\s*([^;]+)/g)) {
        const allowed = wrappingValues.get(property.toLowerCase().replace(/^-webkit-(?=flex-)/, ""));
        if (allowed) {
          assert.match(
            value.replace(/!\s*important\s*$/i, "").trim(),
            allowed,
            `${selector.trim()} { ${property}: ${value.trim()} }`,
          );
        }
      }
    }
  }
  assert.match(css, /\.scope-note\s*>\s*\.pill,\s*\.scope-note\s*>\s*\.fresh\s*\{\s*white-space:\s*nowrap;\s*\}/);
  assert.doesNotMatch(css, /\.scope-note\s*>\s*\*/);
});

test("stripPreloadMarkers replaces Vite 8 hex-suffixed and bare preload placeholders cleanly", () => {
  const sample =
    'await k4(async()=>({z:e}),__VITE_PRELOAD__77db7e75b2ad8ec256407bb66ed6f610,import.meta.url);' +
    'const a="__VITE_PRELOAD__77db7e75b2ad8ec256407bb66ed6f610";' +
    "const b='__VITE_PRELOAD__';" +
    "const c=__VITE_PRELOAD__;" +
    'const keep="MY__VITE_PRELOAD__NAME";';
  const out = stripPreloadMarkers(sample);
  assert.equal(
    out,
    'await k4(async()=>({z:e}),void 0,import.meta.url);' +
      "const a=void 0;" +
      "const b=void 0;" +
      "const c=void 0;" +
      'const keep="MY__VITE_PRELOAD__NAME";',
  );
});

test("built dist/mcp-app.html is a self-contained single file with valid ES module syntax", () => {
  assert.ok(fs.existsSync(bundlePath), `Expected built bundle at ${bundlePath} — run npm run build first`);
  const html = fs.readFileSync(bundlePath, "utf8");

  // Single-file CSP contract: no external script or stylesheet references.
  assert.ok(!/<script\b[^>]*\bsrc=/i.test(html), "dist/mcp-app.html must inline all scripts");
  for (const [, attrs] of html.matchAll(/<link\b([^>]*)>/gi)) {
    assert.ok(
      !(/\brel=["']?stylesheet["']?/i.test(attrs) && /\bhref=/i.test(attrs)),
      `dist/mcp-app.html must inline all styles, found external <link${attrs}>`,
    );
  }

  const openScripts = html.match(/<script\b/gi) ?? [];
  const closeScripts = html.match(/<\/script\s*>/gi) ?? [];
  assert.ok(openScripts.length >= 1, "dist/mcp-app.html must contain at least one inline <script>");
  assert.equal(openScripts.length, closeScripts.length, "dist/mcp-app.html must have balanced <script> tags");

  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)];
  assert.equal(scripts.length, openScripts.length);

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "bqaa-mcp-bundle-check-"));
  try {
    for (let i = 0; i < scripts.length; i++) {
      const attrs = scripts[i][1];
      const code = scripts[i][2];
      assert.ok(code.trim().length > 0, `inline script #${i} must be non-empty`);
      assert.ok(!code.includes("__VITE_PRELOAD__"), `inline script #${i} must not leak __VITE_PRELOAD__ markers`);
      assert.ok(
        !/\bvoid\s+0[0-9a-fA-F]{4,}/.test(code),
        `inline script #${i} must not contain corrupted void 0<hex> tokens`,
      );
      const ext = /\btype=["']?module["']?/i.test(attrs) ? ".mjs" : ".cjs";
      const tmpScript = path.join(tmpDir, `script-${i}${ext}`);
      fs.writeFileSync(tmpScript, code, "utf8");
      // Uses Node's V8 parser in true ESM/CJS mode to verify zero SyntaxErrors.
      try {
        execFileSync(process.execPath, ["--check", tmpScript], { encoding: "utf8", stdio: "pipe" });
      } catch (err) {
        const detail = err && typeof err === "object" && "stderr" in err ? String(err.stderr).trim() : String(err);
        assert.fail(`inline script #${i} failed JS syntax check:\n${detail}`);
      }
    }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
