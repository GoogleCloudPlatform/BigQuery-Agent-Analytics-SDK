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

function assertScopeNoteWraps(css) {
  const rules = css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g);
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
    const override = [...rule.matchAll(/(?:^|;)\s*([\w-]+)\s*:\s*([^;]+)/g)]
      .find(([, property, value]) => {
        const allowed = wrappingValues.get(property.toLowerCase().replace(/^-webkit-(?=flex-)/, ""));
        return allowed && !allowed.test(value.replace(/!\s*important\s*$/i, "").trim());
      });
    if (!override) continue;

    // Keep attribute-only compounds and hide escaped selector punctuation.
    let subject = selector.replace(
      /(\\[\s\S])|\[(?:"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|\\[\s\S]|[^\]"'\\])*\]/g,
      (_, escape) => {
        if (!escape) return "[]";
        // Hex escapes can spell any name, so reject them.
        assert.doesNotMatch(
          escape,
          /^\\[0-9a-f]/i,
          `${selector.trim()} — the scope-note wrapping check cannot follow hex escapes. Use the unescaped name or, for a class that starts with a digit, an attribute selector such as [class~="2xl"].`,
        );
        return /[\w-]/.test(escape[1]) ? escape[1] : "_";
      },
    );
    while (/\([^()]*\)/.test(subject)) {
      subject = subject.replace(/(::?[\w-]+)?\(([^()]*)\)/g, (_, pseudo = "", args) => {
        const nestedNote = args.includes("@note");
        const hasNote = nestedNote || /[.#]scope-note(?![\w-])/i.test(args);
        if (hasNote) {
          const excludesNote = /^:not$/i.test(pseudo)
            && args.split(",").some((arg) => /^[ \t\r\n\f]*[.#]scope-note[ \t\r\n\f]*$/.test(arg));
          assert.ok(
            !nestedNote && (/^:has$/i.test(pseudo) || excludesNote),
            `${selector.trim()} — the scope-note wrapping check cannot follow this selector function. Target the intended elements directly with a class.`,
          );
        }
        // Mark nested notes and keep the pseudo-element marker.
        return pseudo + (hasNote ? "@note" : "");
      });
    }
    // Match the scope note itself and skip pseudo-elements.
    if (/[.#]scope-note(?![\w-])(?:(?!::|:(?:before|after|first-line|first-letter)(?![\w-]))[^,\s>+~])*(?=\s*(?:,|$))/i.test(subject)) {
      const [, property, value] = override;
      assert.fail(`${selector.trim()} { ${property}: ${value.trim()} }`);
    }
  }
}

test("the scope note can wrap at any width", () => {
  const source = fs.readFileSync(path.join(root, "src", "styles.css"), "utf8");
  const css = source.replace(/\/\*[\s\S]*?\*\//g, "");
  const scope = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .find(([, selector]) => selector.trim() === ".scope-note")?.[2] ?? "";
  assert.match(scope, /flex-wrap:\s*wrap;/);
  assert.match(scope, /overflow-wrap:\s*anywhere;/);
  assert.match(scope, /(?:^|;)\s*white-space:\s*normal;/);
  assertScopeNoteWraps(source);
  assert.match(css, /\.scope-note\s*>\s*\.pill,\s*\.scope-note\s*>\s*\.fresh\s*\{\s*white-space:\s*nowrap;\s*\}/);
  assert.doesNotMatch(css, /\.scope-note\s*>\s*\*/);
});

test("the scope note CSS guard accepts wrapping rules and rejects wrapping overrides", () => {
  const nowrap = (selector) => selector + " { white-space: nowrap; }";
  const cases = [
    [true, [
      "/*\n.scope-note { white-space: nowrap; }\n*/",
      ...[
        '.scope-note [data-x="foo"]', ".scope-note>[hidden]", ".scope-note+[hidden]",
        ".scope-note~[hidden]", '[data-x=".scope-note"]',
        ".scope-note::marker", ".scope-note::part(label)", ".scope-note:before",
        ".scope-note:after", ".scope-note:first-line", ".scope-note:first-letter",
        "div:has(> .scope-note)", "div:not( .scope-note, .x )",
        "div:NOT(.x, #scope-note )", ".scope-note-x, #scope-note-x",
        ":is(.scope-note-x, #scope-note-x)", ':is([data-x=".scope-note"], .x)',
        ".scope-noteworthy, #scope-note_2",
        "div:not(.scope\\-note)", ".scope-note\\.x",
        "div:not(.x\\,y, .scope-note)", '[data-x="\\2e scope-note"]',
        "div:HAS(> .scope-note)", "div:not(\n\t.scope-note\r\n\f)",
      ].map(nowrap),
      ":is(.scope-note, .other) { color: red; }",
      ".\\31 0px { color: red; }",
      ":is(.scope-note, .other) { white-space: normal; }",
      ".scope-note { color: red; WHITE-SPACE : NORMAL ! IMPORTANT }",
      ".scope-note { white-space: pre-wrap; white-space: pre-line; white-space: break-spaces; }",
      ".scope-note { text-wrap: wrap; text-wrap: balance; text-wrap: pretty; text-wrap: stable; text-wrap-mode: wrap; }",
      ".scope-note { flex-wrap: wrap; -WEBKIT-FLEX-WRAP: wrap-reverse; }",
      ".scope-note { flex-flow: wrap; flex-flow: wrap-reverse; flex-flow: row wrap-reverse; }",
      ".scope-note { -webkit-flex-flow: column-reverse wrap; flex-flow: wrap-reverse row-reverse; flex-flow: wrap column; }",
      ".scope-note { overflow-wrap: anywhere; word-wrap: anywhere; }",
      ".scope-note { overflow: visible auto; overflow: auto scroll; overflow: scroll visible; overflow: scroll; }",
      ".scope-note { overflow-x: visible; overflow-x: auto; overflow-x: scroll; }",
      ".scope-note { overflow-inline: visible; overflow-inline: auto; overflow-inline: scroll; }",
    ]],
    [false, [
      ...[
        '.scope-note[data-x="a b > + ~ , ::before ]"]',
        ".scope-note[data-x='a ] \\' b']",
        '.scope-note[data-x="a ] \\" b"]',
        ".scope-note[data-x=a\\]b\\ c]",
        ".scope-note[data-x=a\\] i]",
        ".w-\\[10px\\] .scope-note[hidden]",
        ".scope-note.foo\\[a\\ b\\][hidden]", ".scope-note.foo\\2E bar",
        ".scope-note.x\\e9 y", ".scope-note.x\\E9 y",
        '.scope-note[data-x="a\\\n b"]',
        ".scope-note[data-x='a\\\n b']",
        ":is(.scope-note, .x)", ":where(#scope-note)", ":nth-child(2n of .scope-note)",
        ":not(:not(.scope-note))", ":has(:not(.scope-note))", ":-webkit-any(.scope-note)",
        "::slotted(.scope-note)",
        "div:not(.scope-note.stale)", ".brand :not(.scope-note:empty)", "div:not(.scope-note .x)", "div:not(.x .scope-note)",
        "div:not(.scope-note\ufeff)", "div:not(\ufeff.scope-note)",
        "div:not(.scope\\-note.stale)", ".scope\\-note", ".sco\\pe-note",
        "div:not(.scope\\2d note.stale)", "div:not(.scope\\2d\r\nnote.stale)",
        "div:not(.x\\,.scope-note, .other)", "div:not(\\,.scope-note)", "div:not(.SCOPE-NOTE)",
        "div:not(.scope-note-x, .scope-note.stale)", ".scope-note:not(.x)", ".x,.scope-note",
        ".scope-note,.x", ".x>.scope-note:hover", "#scope-note",
        // These fixtures check the guard's conservative parsing.
        ".SCOPE-NOTE", "::not(.scope-note)", "::has(.scope-note)", ".scope-note:before-extra",
      ].map(nowrap),
      "@media (max-width: 30rem) { .scope-note { white-space: nowrap !important; } }",
      ".scope-note { white-space: /* keep on one line */ nowrap; }",
      ".scope-note { WHITE-SPACE: inherit; }",
      ".scope-note { color: red; text-wrap: nowrap; }",
      ".scope-note { text-wrap-mode: nowrap; }",
      ".scope-note { flex-wrap: nowrap; }",
      ".scope-note { white-space: normal; flex-wrap: nowrap; }",
      ".scope-note { flex-flow: row nowrap; }",
      ".scope-note { flex-flow: nowrap column; }",
      ".scope-note { -webkit-flex-wrap: nowrap ! important; }",
      ".scope-note { -webkit-flex-flow: column nowrap; }",
      ".scope-note { overflow-wrap: break-word; }",
      ".scope-note { word-wrap: normal; }",
      ".scope-note { overflow: visible hidden; }",
      ".scope-note { overflow: clip visible; }",
      ".scope-note { overflow-x: hidden; }",
      ".scope-note { overflow-inline: clip; }",
      ".scope-note { all: initial; }",
    ]],
  ];
  for (const [wraps, snippets] of cases) {
    for (const css of snippets) {
      if (wraps) assert.doesNotThrow(() => assertScopeNoteWraps(css), css);
      else assert.throws(() => assertScopeNoteWraps(css), assert.AssertionError, css);
    }
  }
  for (const declarations of ["white-space: normal; flex-wrap: nowrap;", "flex-wrap: nowrap; white-space: nowrap;"]) {
    assert.throws(() => assertScopeNoteWraps(`.scope-note { ${declarations} }`), {
      name: "AssertionError",
      message: ".scope-note { flex-wrap: nowrap }",
    });
  }
  assert.throws(() => assertScopeNoteWraps(".scope-note { white-space: nowrap; flex-wrap: nowrap; }"), {
    name: "AssertionError",
    message: ".scope-note { white-space: nowrap }",
  });
  assert.throws(() => assertScopeNoteWraps(nowrap(".brand:not(:has(.scope-note))")), {
    name: "AssertionError",
    message: /\.brand:not\(:has\(\.scope-note\)\).*Target the intended elements directly with a class\./,
  });
  assert.throws(() => assertScopeNoteWraps(nowrap(".\\32 xl")), {
    name: "AssertionError",
    message: /cannot follow hex escapes\. Use the unescaped name or, for a class that starts with a digit, an attribute selector such as \[class~="2xl"\]\./,
  });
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
