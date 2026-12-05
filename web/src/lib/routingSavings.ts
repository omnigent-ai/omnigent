/** Versioned availability; only a complete, unexpired estimate carries amounts. */
export type RoutingSavings =
  | { status: "disabled" | "pending" | "unavailable"; revision?: string }
  | {
      status: "ready";
      revision: string;
      actualCostUsd: number;
      baselineCostUsd: number;
      savedUsd: number;
      percent: number;
      expiresAt: number;
    };

/** Invalid or newer producers clear an older estimate instead of leaving it visible. */
export function parseRoutingSavings(raw: unknown): RoutingSavings | undefined {
  if (raw === undefined) return undefined;
  const unavailable = { status: "unavailable" } as const;
  if (raw === null || typeof raw !== "object") return unavailable;
  const value = raw as Record<string, unknown>;
  if (value.version !== 1) return unavailable;
  if (value.status === "disabled" || value.status === "pending" || value.status === "unavailable") {
    return {
      status: value.status,
      ...(typeof value.revision === "string" ? { revision: value.revision } : {}),
    };
  }
  if (value.status !== "ready" || typeof value.revision !== "string") return unavailable;
  const amounts = [
    value.actual_cost_usd,
    value.baseline_cost_usd,
    value.saved_usd,
    value.percent,
    value.expires_at,
  ];
  if (!amounts.every((amount) => typeof amount === "number" && Number.isFinite(amount)))
    return unavailable;
  const [actualCostUsd, baselineCostUsd, savedUsd, percent, expiresAt] = amounts as number[];
  if (actualCostUsd < 0 || baselineCostUsd <= 0 || expiresAt <= 0) return unavailable;
  if (
    Math.abs(baselineCostUsd - actualCostUsd - savedUsd) > 1e-8 ||
    Math.abs((savedUsd / baselineCostUsd) * 100 - percent) > 1e-6
  )
    return unavailable;
  return {
    status: "ready",
    revision: value.revision,
    actualCostUsd,
    baselineCostUsd,
    savedUsd,
    percent,
    expiresAt: expiresAt * 1000,
  };
}

/** A late price/snapshot response must not restore an older accounting total. */
export function mergeRoutingSavings(
  current: RoutingSavings | null,
  next: RoutingSavings | null,
): RoutingSavings | null {
  if (next?.status !== "ready" || !current?.revision) return next;
  const previous = current.revision.split(":");
  const incoming = next.revision.split(":");
  return previous[0] === incoming[0] && Number(previous[1]) > Number(incoming[1]) ? current : next;
}
