import { useEffect, useState } from "react";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

/** Shared by the cost chip, overview and mobile/desktop session details. */
export function RoutingSavings({ compact = false }: { compact?: boolean }) {
  const savings = useChatStore((state) => state.sessionRoutingSavings);
  const [now, setNow] = useState(Date.now);
  const expiresAt = savings?.status === "ready" ? savings.expiresAt : null;
  useEffect(() => {
    if (expiresAt === null) return;
    const timer = window.setTimeout(() => setNow(Date.now()), Math.max(0, expiresAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [expiresAt]);
  if (!savings || savings.status !== "ready" || savings.expiresAt <= Math.max(now, Date.now()))
    return null;
  const extra = savings.savedUsd < 0;
  const percent = `${Math.abs(savings.percent).toFixed(0)}%`;
  const label = extra ? "Est. extra cost" : "Est. saved";
  const color = extra
    ? "text-warning"
    : savings.savedUsd > 0
      ? "text-success"
      : "text-muted-foreground";
  if (compact) {
    return (
      <span className={cn("ml-2 border-l border-current/30 pl-2", color)}>
        {label} {percent}
      </span>
    );
  }
  return (
    <div className={cn("min-w-0 border-l-2 border-current pl-2 text-xs", color)}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-1">
        <span>{label}</span>
        <span className="font-mono tabular-nums">
          {formatSessionCostUsd(Math.abs(savings.savedUsd))} ({percent})
        </span>
      </div>
      <p className="mt-1 text-muted-foreground">
        {formatSessionCostUsd(savings.actualCostUsd)} with routing, compared with{" "}
        {formatSessionCostUsd(savings.baselineCostUsd)} at the main model's rates. Same recorded
        tokens, including cache usage. Routing-enabled work only.
      </p>
    </div>
  );
}
