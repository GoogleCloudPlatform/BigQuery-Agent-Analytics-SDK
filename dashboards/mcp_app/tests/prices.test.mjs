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

// Price book rules of the Cost view (#1015). The page itself is covered by the
// mounted Cost tests in mcp-app-mounted.test.mjs.
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  costOf,
  hasModelName,
  isUnconfirmedZero,
  parsePriceInput,
  parseSavedPrices,
  priceOf,
  toSavedPrice,
} from "../src/prices.js";

const NOT_SET = { in: null, out: null };

test("costOf needs both prices, except when no tokens were used", () => {
  assert.deepEqual(costOf({ in: 2, out: 4 }, 3_000_000, 500_000), { costIn: 6, costOut: 2, cost: 8 });
  assert.deepEqual(costOf({ in: 0, out: 0 }, 3_000_000, 500_000), { costIn: 0, costOut: 0, cost: 0 });
  assert.equal(costOf(NOT_SET, 3_000_000, 500_000), null);
  assert.equal(costOf({ in: 2, out: null }, 3_000_000, 0), null, "also when only the priced side was used");
  assert.equal(costOf({ in: null, out: 4 }, 3_000_000, 500_000), null);
  assert.equal(costOf({ in: 2, out: null }, 0, 1), null, "one token is enough to need a price");
  assert.deepEqual(costOf(NOT_SET, 0, 0), { costIn: 0, costOut: 0, cost: 0 });
});

test("parsePriceInput keeps empty and invalid entries apart from 0", () => {
  for (const [text, price] of [["0", 0], ["0.00", 0], ["1.25", 1.25], [" 3 ", 3], ["1e-3", 0.001]]) {
    assert.equal(parsePriceInput(text), price, JSON.stringify(text));
  }
  for (const text of ["", "  ", "-0.01", "abc", "1,5", "NaN", "Infinity", "1e999"]) {
    assert.equal(parsePriceInput(text), null, JSON.stringify(text));
  }
});

test("priceOf replaces a built-in price with the whole saved entry", () => {
  const price = (entry, model = "gemini-2.5-pro") =>
    priceOf(parseSavedPrices(entry === undefined ? null : JSON.stringify({ [model]: entry })), model);
  assert.deepEqual(price(undefined), { in: 1.25, out: 10 });
  assert.deepEqual(price({ in: 3, out: 6 }), { in: 3, out: 6 });
  assert.deepEqual(price({ in: null, out: null }), NOT_SET);
  assert.deepEqual(price({ in: 3 }), { in: 3, out: null }, "no built-in price for the missing half");
  assert.deepEqual(price({ in: -1, out: "10" }), NOT_SET, "damaged values are not prices");
  assert.deepEqual(price("text"), { in: 1.25, out: 10 }, "an unreadable entry says nothing about the model");
  assert.deepEqual(price({ in: 1, out: 1 }, "__proto__"), { in: 1, out: 1 });
  for (const model of ["constructor", "toString", "__proto__", "other"]) {
    assert.deepEqual(priceOf(parseSavedPrices(null), model), NOT_SET, model);
  }
});

test("a saved 0 and 0 is free only with the mark the editor now adds", () => {
  const old = parseSavedPrices('{"m":{"in":0,"out":0}}');
  assert.equal(isUnconfirmedZero(old, "m"), true);
  assert.deepEqual(priceOf(old, "m"), NOT_SET);

  const saved = parseSavedPrices(JSON.stringify({ m: toSavedPrice({ in: 0, out: 0 }) }));
  assert.equal(isUnconfirmedZero(saved, "m"), false);
  assert.deepEqual(priceOf(saved, "m"), { in: 0, out: 0 });

  for (const price of [{ in: 0, out: 1 }, { in: 1, out: 0 }, { in: 0, out: null }, NOT_SET]) {
    assert.deepEqual(toSavedPrice(price), price, "only 0 and 0 is ambiguous");
    assert.equal(isUnconfirmedZero(new Map([["m", price]]), "m"), false);
  }
});

test("rows without a model name never get a price", () => {
  for (const id of [null, undefined, "", " ", "(unknown)"]) {
    assert.equal(hasModelName(id), false, JSON.stringify(id));
    assert.deepEqual(priceOf(new Map([[id, { in: 1, out: 1 }]]), id), NOT_SET);
  }
  assert.equal(hasModelName("unknown"), true);
});
