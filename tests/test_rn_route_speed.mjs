import assert from "node:assert/strict";
import { rankRoutes, routeSpeed } from "../rn/packages/shared/src/ui/routeSpeed.ts";

const measure = (first, rate, status = "ok") => routeSpeed({
  status, first_token_seconds: first, output_token_count_per_second: rate,
});
const scores = new Map([
  ["fastest-start", measure(0.05, 10).seconds],
  ["fastest-stream", measure(12, 150).seconds],
  ["balanced", measure(0.5, 60).seconds],
  ["same", measure(0.5, 60).seconds],
]);
const keys = ["missing", "fastest-start", "fastest-stream", "same", "failed", "balanced"];
const rows = keys.map(key => ({ key }));
assert.deepEqual(rankRoutes(rows, scores).map(row => row.key),
  ["same", "balanced", "fastest-stream", "fastest-start", "missing", "failed"]);
assert.deepEqual(rows.map(row => row.key), keys);
assert.ok(measure(0.1, 40).seconds < measure(1, 40).seconds);
assert.ok(measure(0.1, 80).seconds < measure(0.1, 40).seconds);
assert.ok(measure(0, 40).seconds > 0);
for (const args of [[null, 10], [0, null], [-1, 50], [1, 0], [0, Infinity], [NaN, 10], [1, 10, "error"]]) {
  assert.equal(measure(...args), undefined);
}
