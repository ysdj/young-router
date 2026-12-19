import type { TranslationKey, Translator } from "../i18n/types";

const STATUS_KEYS: Record<string, TranslationKey> = {
  pending: "logs.sending",
  sending: "logs.sending",
  stream: "logs.streaming",
  success: "logs.success",
  succeeded: "logs.success",
  failure: "logs.failed",
  failed: "logs.failed",
  error: "logs.failed",
  stuck: "logs.stuck",
  queued: "logs.queued",
  aborted: "logs.aborted",
};

export const PARALLEL_REASON_KEYS: Record<string, TranslationKey> = {
  head_hedge_lost: "logs.aborted.reasonHeadHedgeLost",
  head_hedge_abandoned: "logs.aborted.reasonClientDisconnect",
};

type Attempt = {
  internal_attempt?: unknown;
  dispatch_mode?: unknown;
  attempt_outcome?: unknown;
  hedge_target?: unknown;
  parallel_attempt_active?: unknown;
  aborted?: { reason?: string };
  queue_wait?: { reason?: string; retry_after_seconds?: number };
  late_callback?: { status?: string };
  error?: { retry_after_seconds?: number };
};

/** Use raw milliseconds: rounding the two times first can erase a short generation. */
export function formatLogTokenSpeed(firstTokenMs: string, durationMs: string, outputTokens: string): string {
  if (!firstTokenMs || !durationMs || !outputTokens) return "";
  const wait = Number(firstTokenMs);
  const generationMs = Number(durationMs) - wait;
  if (wait < 0 || generationMs <= 0) return "";
  const rate = Number(outputTokens) * 1000 / generationMs;
  if (!Number.isFinite(rate) || rate <= 0) return "";
  return rate < 0.1 ? "<0.1" : String(Math.round(rate * 10) / 10);
}

export function requestStatusLabel(value: string, translate: Translator): string {
  const key = STATUS_KEYS[value.trim().toLowerCase()];
  return key ? translate(key) : value;
}

/** A dispatch role survives completion. Only the status says what happened. */
export function requestLogPresentation(value: string, record: Attempt, translate: Translator) {
  const key = STATUS_KEYS[value.trim().toLowerCase() || (record.error ? "failure" : "")];
  const active = key === "logs.sending" || key === "logs.streaming";
  const failed = key === "logs.failed" || key === "logs.stuck";
  const reason = key === "logs.aborted" ? record.aborted?.reason : undefined;
  const queued = active && record.queue_wait?.reason === "upstream-queued";
  const unused = key === "logs.aborted" && (reason === "head_hedge_lost" || (!reason && record.attempt_outcome === "hedge_loser"));
  const unknown = reason === "stale" || reason === "no_terminal_callback";
  const status = unused ? translate("logs.notUsed")
    : unknown ? translate("logs.outcomeUnknown")
    : queued ? translate("logs.queued")
    : key ? translate(key) : value;
  const details: string[] = [];
  if (unused) details.push(translate(PARALLEL_REASON_KEYS.head_hedge_lost));
  const outcome = record.attempt_outcome;
  if (record.internal_attempt === "head_hedge" || outcome === "hedge_winner" || outcome === "hedge_in_flight") {
    details.push(translate("logs.parallelRoute"));
  } else if (record.dispatch_mode === "fallback" || outcome === "fallback_winner" || outcome === "fallback_in_flight") {
    details.push(translate("logs.backupRoute"));
  } else if (record.dispatch_mode === "recovery") {
    details.push(translate("logs.recoveryAttempt"));
  } else if (record.hedge_target === true) {
    details.push(translate("logs.originalRoute"));
  }
  if (active && record.parallel_attempt_active === true) details.push(translate("logs.parallelActive"));
  const wait = queued ? record.queue_wait?.retry_after_seconds : failed ? record.error?.retry_after_seconds : undefined;
  if (typeof wait === "number") details.push(translate("logs.requestRetryAfter", { value: wait }));
  if (record.late_callback?.status === "success" || record.late_callback?.status === "succeeded") {
    details.push(translate("logs.lateCallback"));
  }
  return { status, details, failed, aborted: key === "logs.aborted" && !unused };
}

export type TraceState = "succeeded" | "selected" | "failed" | "attempted" | "not_used" | "interrupted";
export type TraceOutcome = "succeeded" | "failed" | "unknown" | "interrupted";

export function routeTraceState(event: string, status: string, failed: boolean): TraceState {
  if (status === "not_used" || status === "interrupted") return status;
  if (failed) return "failed";
  if (event === "deployment_success") return "succeeded";
  if (event === "selected_deployment") return "selected";
  return "attempted";
}

export function routeTraceOutcome(attempts: readonly { state: TraceState }[]): TraceOutcome {
  // Parallel attempts can coexist. Their count proves neither a failover nor
  // a successful delivery. A selection alone has no recorded outcome.
  if (attempts.some((attempt) => attempt.state === "succeeded")) return "succeeded";
  if (attempts.some((attempt) => attempt.state === "interrupted")) return "interrupted";
  const used = attempts.filter((attempt) => attempt.state !== "not_used");
  return used.length && used.every((attempt) => attempt.state === "failed") ? "failed" : "unknown";
}
