import { useEffect } from "react";
import { type PendingWorkItem, registerPendingWork } from "@/lib/pendingWork";

/** Keep `item` registered as unsaved work while it isn't null. */
export function usePendingWork(item: PendingWorkItem | null): void {
  const kind = item?.kind;
  const name = item?.name;
  useEffect(() => {
    if (kind === undefined) return;
    return registerPendingWork(name === undefined ? { kind } : { kind, name });
  }, [kind, name]);
}
