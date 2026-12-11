import { useLocation, useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { PROJECT_ID_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";

/** The absolute app link that opens a ticket on the current project's board. */
export function useFactoryTicketLink(ticketId: string): string {
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  const params = new URLSearchParams({ [PROJECT_PANEL_TICKET_PARAM]: ticketId });
  const projectId = new URLSearchParams(search).get(PROJECT_ID_PARAM);
  if (projectId !== null) params.set(PROJECT_ID_PARAM, projectId);
  return getShareableAppLink(pathname, rebasePath, params);
}
