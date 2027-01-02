// The notices that say how each of a Browser tab's design requests went.
import { useCallback, useEffect, useState } from "react";
import { useDesignOutbox, type DesignRequest } from "./core/designOutbox";
import { NOTICE_MS } from "./layerParts";

const OUTCOME_NOTICES: Partial<Record<DesignRequest["status"], string>> = {
  sent: "Sent to agent.",
};

/** Say when one of this tab's requests is sent, or why it wasn't. */
export function useOutboxNotices(tabId: string, onNotice: (message: string) => void): void {
  useEffect(() => {
    const statuses = (requests: readonly DesignRequest[]) =>
      new Map(requests.filter((r) => r.tabId === tabId).map((r) => [r.id, r.status]));
    let previous = statuses(useDesignOutbox.getState().requests);
    return useDesignOutbox.subscribe(({ requests }) => {
      for (const request of requests) {
        if (request.tabId !== tabId || previous.get(request.id) === request.status) continue;
        const message = OUTCOME_NOTICES[request.status] ?? request.error;
        if (message) onNotice(message);
      }
      previous = statuses(requests);
    });
  }, [tabId, onNotice]);
}

/**
 * A tab's tools' notice, shown for NOTICE_MS, with its requests' outcomes among them. Each
 * notice is its own object, so the same message again shows its full time.
 */
export function useToolNotice(tabId: string): [string | null, (text: string | null) => void] {
  const [shown, setShown] = useState<{ text: string } | null>(null);
  const setNotice = useCallback(
    (text: string | null) => setShown(text === null ? null : { text }),
    [],
  );
  useEffect(() => {
    if (!shown) return;
    const timer = setTimeout(() => setShown(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [shown]);
  useOutboxNotices(tabId, setNotice);
  return [shown?.text ?? null, setNotice];
}
