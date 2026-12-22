import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import ts from "../rn/node_modules/typescript/lib/typescript.js";

// Exercise the pane's presentation functions without loading its native host.
const source = readFileSync(new URL("../rn/packages/shared/src/ui/YoungRouterApp.tsx", import.meta.url), "utf8");
const functions = source.slice(source.indexOf("function modelProbePresentation("), source.indexOf("function stringList("));
const helpers = source.slice(source.indexOf("function asRecord("), source.indexOf("function asRecords("))
  + source.slice(source.indexOf("function stringValue("), source.indexOf("function booleanValue("))
  + source.slice(source.indexOf("function booleanValue("), source.indexOf("function numberValue("));
const localeSource = readFileSync(new URL("../rn/packages/shared/src/i18n/zh-Hans.ts", import.meta.url), "utf8")
  .replace('import type { TranslationKey } from "./types";', "")
  .replace("export const zhHans", "const zhHans");
const compiled = ts.transpile(`${localeSource}\n${helpers}\n${functions}\n({ present: modelProbePresentation, words: zhHans });`, {
  target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None,
});
const { present, words } = runInNewContext(compiled);
const translate = (key, values = {}) => Object.entries(values).reduce(
  (text, [name, value]) => text.replaceAll(`{${name}}`, String(value)), words[key] ?? key,
);
const surfaces = ["openai/responses", "openai/chat", "anthropic"].map(surface => ({ surface, available: true, status: "ok" }));
const skipped = { kind: "identity", surfaces, degradation: { status: "skipped", detail: "No reference for this model" } };
const noPlan = { deep_probe: { includes_degradation: false } };
const reading = present(noPlan, skipped, translate);
assert.equal(reading.compactSentence, "结果: 真伪: 无可比对指纹");
assert.ok(reading.full.includes("No reference for this model"));
assert.ok(!reading.full.includes("3/3 可用"));
assert.ok(!reading.compactSentence.includes("3/3"));

const mismatch = {
  ...skipped,
  degradation: {
    status: "mismatch", target: "advertised-model", label: "observed-model",
    detectors: [{ name: "tok-english", value: "49" }],
    candidates: [{ model: "observed-model", hits: 6, total: 6 }],
  },
};
const identified = present(noPlan, mismatch, translate);
assert.equal(identified.compactSentence, "结果: 疑似observed-model");
assert.ok(identified.full.includes('"tok-english"'));
assert.ok(identified.full.includes('"hits": 6'));
assert.ok(!identified.full.includes("{label}"));
assert.equal(present(noPlan, { ...skipped, degradation: { status: "unknown" } }, translate).compactSentence, "结果: 核验存疑");
assert.equal(present(noPlan, { ...skipped, degradation: {} }, translate).compactSentence, "结果: 核验不可用");

const stored = { ...noPlan, probe: { ...skipped, surfaces: Object.fromEntries(surfaces.map(({ surface, ...value }) => [surface, value])) } };
assert.equal(present(stored, undefined, translate).compactSentence, reading.compactSentence);
assert.equal(present(stored, null, translate).compactSentence, "");
assert.equal(present(noPlan, { ...skipped, kind: "reachability", degradation: { status: "not_run" } }, translate).compactSentence, "结果: 3/3 可用");
for (const kind of ["precision", "speed", "full"]) {
  const finding = present(noPlan, {
    ...mismatch, kind,
    precise: { status: "captured" },
    speed_test: { status: "ok", first_token_seconds: 1, output_token_count_per_second: 30 },
  }, translate);
  assert.ok(!finding.full.includes("3/3 可用"), kind);
}
const burst = present(noPlan, {
  kind: "speed",
  speed_test: {
    status: "ok", first_token_seconds: 12.5, output_token_count: 8784,
    detail: "Measured 8784 output tokens; they arrived in one burst, so no generation rate can be read from them",
  },
}, translate);
assert.equal(burst.compact, "首输出 12500 ms（上游把回答攒成一整批发回，测不出生成速率）");
assert.ok(!burst.full.includes("? tokens/秒"));
assert.ok(burst.full.includes("one burst"));
console.log("Probe presentation regressions passed");
