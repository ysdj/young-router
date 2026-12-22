// The route row's speed reading: an ok measurement with a finite positive
// rate and a first-output wait.  The row shows the two numbers beside the
// route; it does not combine them into a score or reorder routes.
export function routeSpeed(speed: Record<string, unknown>): number | undefined {
  const rate = speed.output_token_count_per_second;
  const first = speed.first_token_seconds;
  if (speed.status !== "ok" || typeof rate !== "number" || !Number.isFinite(rate) || rate <= 0
    || typeof first !== "number" || !Number.isFinite(first) || first < 0) return undefined;
  return rate;
}
