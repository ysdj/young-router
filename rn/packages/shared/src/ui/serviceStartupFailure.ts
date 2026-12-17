import type { Translator } from "../i18n/types";
import type { ServiceStatus } from "../types";

/** Core retains the last failed attempt while a new one is starting. */
export function serviceStartupFailure(service: ServiceStatus | undefined, translate: Translator): string | undefined {
  if (!service?.detail || service.state === "running" || service.port_conflict) return undefined;
  const exit = /^exit (-?\d+)$/.exec(service.detail);
  const reason = exit ? translate("service.exitCode", { code: exit[1] })
    : service.detail === "timeout" ? translate("service.startTimeout") : service.detail;
  return translate("service.lastStartFailed", { reason });
}
