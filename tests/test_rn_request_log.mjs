import assert from "node:assert/strict";
import { createTranslator } from "../rn/packages/shared/src/i18n/index.ts";
import { formatLogTokenSpeed, requestLogPresentation, requestStatusLabel, routeTraceOutcome, routeTraceState } from "../rn/packages/shared/src/ui/requestLog.ts";

assert.equal(formatLogTokenSpeed("1200", "3200", "123"), "61.5");
assert.equal(formatLogTokenSpeed("1010", "1040", "4"), "133.3");
assert.equal(formatLogTokenSpeed("0", "1000", "20"), "20");
for (const input of [["", "3200", "123"], ["1200", "", "123"], ["1200", "3200", ""], ["1200", "1200", "10"], ["1200", "1100", "10"], ["1200", "3200", "0"]]) {
  assert.equal(formatLogTokenSpeed(...input), "");
}

const zh = createTranslator("zh-Hans");
const en = createTranslator("en");
const primary = { hedge_target: true };
const parallel = { internal_attempt: "head_hedge" };
const backup = { dispatch_mode: "fallback" };
function row(status, fields, translate = zh) {
  const result = requestLogPresentation(status, fields, translate);
  return [result.status, ...result.details];
}

assert.deepEqual(row("success", {}), ["成功"]);
assert.deepEqual(row("success", { ...primary, attempt_outcome: "direct_delivery" }), ["成功", "原线路"]);
assert.deepEqual(row("success", { ...parallel, attempt_outcome: "hedge_winner" }), ["成功", "并行线路"]);
assert.deepEqual(row("succeeded", { ...backup, attempt_outcome: "fallback_winner" }), ["成功", "备用线路"]);
assert.deepEqual(row("pending", { ...primary, parallel_attempt_active: true }), ["等待响应", "原线路", "两条线路并行中"]);
assert.deepEqual(row("queued", {}), ["上游排队中"]);
assert.deepEqual(row("queued", {}, en), ["Queued upstream"]);
assert.deepEqual(row("stream", { ...parallel, parallel_attempt_active: true }), ["接收中", "并行线路", "两条线路并行中"]);
assert.deepEqual(row("success", { ...primary, parallel_attempt_active: true }, en), ["Success", "Original route"]);
for (const [fields, role] of [[primary, "原线路"], [parallel, "并行线路"]]) {
  assert.deepEqual(row("aborted", { ...fields, aborted: { reason: "head_hedge_lost" } }), ["未采用", "另一条线路先响应", role]);
  assert.deepEqual(row("aborted", { ...fields, aborted: { reason: "client_disconnect" } }), ["已中断", role]);
  assert.deepEqual(row("aborted", { ...fields, aborted: { reason: "stale" } }), ["结果未知", role]);
}
assert.deepEqual(row("aborted", { ...parallel, aborted: { reason: "no_terminal_callback" } }, en), ["Unknown outcome", "Parallel route"]);
assert.deepEqual(row("aborted", { ...primary, attempt_outcome: "hedge_loser" }, en), ["Not used", "Another route responded first", "Original route"]);
assert.deepEqual(row("failure", { ...parallel, attempt_outcome: "hedge_in_flight" }), ["失败", "并行线路"]);
assert.deepEqual(row("failed", { ...backup, attempt_outcome: "fallback_in_flight" }), ["失败", "备用线路"]);
assert.deepEqual(row("stuck", { late_callback: { status: "success" } }), ["已超时", "已忽略迟到的成功回调"]);
const queue_wait = { reason: "upstream-queued", retry_after_seconds: 5 };
assert.deepEqual(row("pending", { queue_wait }), ["上游排队中", "上游建议等待 5 秒"]);
assert.deepEqual(row("success", { queue_wait }), ["成功"]);
assert.deepEqual(row("failure", { queue_wait, error: queue_wait }), ["失败", "上游建议等待 5 秒"]);
assert.equal(requestStatusLabel("success", en), "Success");
assert.equal(requestStatusLabel("stream", zh), "接收中");
assert.equal(routeTraceState("selected_deployment", "", false), "selected");
assert.equal(routeTraceState("stream_hedge_won", "", false), "attempted");
assert.equal(routeTraceState("deployment_success", "", false), "succeeded");
assert.equal(routeTraceState("deployment_failover_marked", "error", true), "failed");
assert.equal(routeTraceState("deployment_failover_marked", "not_used", true), "not_used");
assert.equal(routeTraceState("deployment_failover_marked", "interrupted", true), "interrupted");
const trace = (...states) => routeTraceOutcome(states.map(state => ({ state })));
assert.equal(trace("selected"), "unknown");
assert.equal(trace("not_used"), "unknown");
assert.equal(trace("not_used", "failed"), "failed");
assert.equal(trace("not_used", "succeeded"), "succeeded");
assert.equal(trace("interrupted", "selected"), "interrupted");
assert.equal(trace("failed", "selected"), "unknown");
assert.equal(trace("attempted", "failed"), "unknown");
assert.equal(trace("failed", "failed"), "failed");
assert.equal(trace("succeeded", "failed"), "succeeded");
assert.equal(trace("selected", "succeeded"), "succeeded");
console.log("Request log outcomes and route roles OK");
