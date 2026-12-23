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

import { defineConfig, type Plugin } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

// Workaround for vite@8 + vite-plugin-singlefile@2.3.3: Vite 8 emits
// `__VITE_PRELOAD__<32-hex>` markers (see Vite's preloadMarkerRE), while
// vite-plugin-singlefile's post generateBundle runs before Vite's cleanup and
// only replaces bare `__VITE_PRELOAD__`, turning the marker into an invalid
// `void 0<32-hex>` token that breaks browser parsing of dist/mcp-app.html.
const VITE8_PRELOAD_MARKER_RE =
  /"__VITE_PRELOAD__(?:[\da-f]{32})?"|'__VITE_PRELOAD__(?:[\da-f]{32})?'|\b__VITE_PRELOAD__(?:[\da-f]{32})?\b/g;

export function stripPreloadMarkers(code: string): string {
  return code.replace(VITE8_PRELOAD_MARKER_RE, "void 0");
}

function stripVite8PreloadMarkers(): Plugin {
  return {
    name: "strip-vite8-preload-markers",
    enforce: "post",
    generateBundle(_options, bundle) {
      for (const item of Object.values(bundle)) {
        if (item.type === "chunk" && item.code.includes("__VITE_PRELOAD__")) {
          item.code = stripPreloadMarkers(item.code);
        }
      }
    },
  };
}

export default defineConfig({
  plugins: [stripVite8PreloadMarkers(), viteSingleFile()],
  build: {
    outDir: "dist",
    assetsInlineLimit: 100_000_000, // fonts must inline — MCP-app CSP blocks external origins
    rollupOptions: {
      input: process.env.INPUT,
    },
  },
});
