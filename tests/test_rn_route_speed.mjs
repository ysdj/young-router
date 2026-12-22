import assert from "node:assert/strict";
import { routeSpeed } from "../rn/packages/shared/src/ui/routeSpeed.ts";

const measure = (first, rate, status = "ok") => routeSpeed({
  status, first_token_seconds: first, output_token_count_per_second: rate,
});
assert.equal(measure(0.5, 60), 60);
assert.equal(measure(0, 40), 40);
for (const args of [[null, 10], [0, null], [-1, 50], [1, 0], [0, Infinity], [NaN, 10], [1, 10, "error"]]) {
  assert.equal(measure(...args), undefined);
}
console.log("Route speed regressions passed");
