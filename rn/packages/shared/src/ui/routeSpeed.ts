// Compare proportional changes across short replies, ordinary answers and
// long generations. An arithmetic mean would collapse to one long reply.
export const REPLY_TOKENS = [64, 512, 2048] as const;

export function routeSpeed(speed: Record<string, unknown>) {
  const rate = speed.output_token_count_per_second;
  const first = speed.first_token_seconds;
  if (speed.status !== "ok" || typeof rate !== "number" || !Number.isFinite(rate) || rate <= 0
    || typeof first !== "number" || !Number.isFinite(first) || first < 0) return undefined;
  const times = REPLY_TOKENS.map((tokens) => first + tokens / rate);
  const seconds = Math.exp(times.reduce((total, time) => total + Math.log(time), 0) / times.length);
  return { rate, first, seconds };
}

export function rankRoutes<T extends { key: string }>(entries: readonly T[], seconds: ReadonlyMap<string, number>): T[] {
  // Stable sort keeps existing priorities for ties and incomplete readings.
  return [...entries].sort((a, b) => {
    const left = seconds.get(a.key);
    const right = seconds.get(b.key);
    if (left === undefined) return right === undefined ? 0 : 1;
    return right === undefined ? -1 : left - right;
  });
}
