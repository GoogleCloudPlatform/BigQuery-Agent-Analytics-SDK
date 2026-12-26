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

// The Cost view's price book: what a model costs, and when that is unknown.
// STATELESS and DOM-free — mcp-app.ts owns localStorage and the inputs.

// $ per 1M tokens. null means "not set", 0 means the user said it is free.
export interface ModelPrice {
  in: number | null;
  out: number | null;
}

export interface ModelCost {
  costIn: number;
  costOut: number;
  cost: number;
}

const DEFAULT_PRICES = new Map<string, ModelPrice>([
  ["gemini-2.5-pro", { in: 1.25, out: 10 }],
  ["gemini-2.5-flash", { in: 0.3, out: 2.5 }],
]);

// queries.ts reports events without a model attribute under this name.
const NO_MODEL_NAME = "(unknown)";

export function hasModelName(modelId: string | null | undefined): modelId is string {
  return !!modelId?.trim() && modelId !== NO_MODEL_NAME;
}

// Saved entries stay raw, so that saving a filtered view writes back the
// models that are not on screen exactly as they were. A damaged book reads as
// an empty one. A Map, because model names come from data ("constructor").
export type SavedPrices = Map<string, unknown>;

export function parseSavedPrices(json: string | null): SavedPrices {
  try {
    const book: unknown = JSON.parse(json ?? "{}");
    return new Map(book && typeof book === "object" && !Array.isArray(book) ? Object.entries(book) : []);
  } catch {
    return new Map();
  }
}

const validPrice = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null);

// The editor used to save 0 for a price nobody entered. Entries where both
// prices are 0 therefore only count as free with the mark toSavedPrice adds.
export function isUnconfirmedZero(saved: SavedPrices, modelId: string): boolean {
  const entry = saved.get(modelId) as { in?: unknown; out?: unknown; free?: unknown } | null | undefined;
  return entry?.in === 0 && entry.out === 0 && entry.free !== true;
}

export function toSavedPrice(price: ModelPrice): ModelPrice & { free?: true } {
  return price.in === 0 && price.out === 0 ? { ...price, free: true } : price;
}

// A saved entry replaces the built-in price as a whole, so a cleared built-in
// price stays cleared.
export function priceOf(saved: SavedPrices, modelId: string | null | undefined): ModelPrice {
  if (!hasModelName(modelId) || isUnconfirmedZero(saved, modelId)) return { in: null, out: null };
  const entry = saved.get(modelId);
  if (entry && typeof entry === "object") {
    const { in: priceIn, out: priceOut } = entry as { in?: unknown; out?: unknown };
    return { in: validPrice(priceIn), out: validPrice(priceOut) };
  }
  return DEFAULT_PRICES.get(modelId) ?? { in: null, out: null };
}

// null: tokens were used and at least one of the two prices is not set.
// No tokens cost nothing at any price, so they never need one.
export function costOf(price: ModelPrice, promptTokens: number, completionTokens: number): ModelCost | null {
  if (!promptTokens && !completionTokens) return { costIn: 0, costOut: 0, cost: 0 };
  if (price.in == null || price.out == null) return null;
  const costIn = (promptTokens / 1e6) * price.in;
  const costOut = (completionTokens / 1e6) * price.out;
  return { costIn, costOut, cost: costIn + costOut };
}

// An empty field is "not set". So is anything that is not a price: reading
// "-1" as 0 would make the model free.
export function parsePriceInput(text: string): number | null {
  return text.trim() === "" ? null : validPrice(Number(text));
}
