import { useCallback, useEffect, useState } from "react";
import type { Ticket } from "@/lib/factoryApi";

export type ReportTicketPages = (source: string, tickets: readonly Ticket[] | null) => void;

/** Retain each mounted lane's loaded rows while the next sort's first page is pending. */
export function useLoadedTicketPages(scope: string) {
  const [loaded, setLoaded] = useState({ scope, pages: new Map<string, readonly Ticket[]>() });
  const report: ReportTicketPages = useCallback(
    (source, tickets) => {
      setLoaded((previous) => {
        if (tickets === null && previous.scope !== scope) return previous;
        const pages = new Map(previous.scope === scope ? previous.pages : []);
        if (tickets === null) {
          if (!pages.delete(source)) return previous;
        } else {
          if (pages.get(source) === tickets) return previous;
          pages.set(source, tickets);
        }
        return { scope, pages };
      });
    },
    [scope],
  );
  const tickets = loaded.scope === scope ? [...loaded.pages.values()].flat() : [];
  return { tickets, report };
}

export function useReportTicketPages(
  report: ReportTicketPages | undefined,
  source: string,
  tickets: readonly Ticket[] | undefined,
) {
  useEffect(() => () => report?.(source, null), [report, source]);
  useEffect(() => {
    if (tickets !== undefined) report?.(source, tickets);
  }, [report, source, tickets]);
}
