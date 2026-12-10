import { useLocation, useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { PROJECT_ID_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";

/** The absolute app link that opens a ticket on the current project's board. */
export function useFactoryTicketLink(
  ticketId: string,
  projectId: string,
  number?: number | null,
): string {
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  if (number != null)
    // Empty params still make a relative host-transform result absolute.
    return getShareableAppLink(
      `/projects/${encodeURIComponent(projectId)}/T-${number}`,
      rebasePath,
      new URLSearchParams(),
    );
  const params = new URLSearchParams({ [PROJECT_PANEL_TICKET_PARAM]: ticketId });
  const routeProjectId = new URLSearchParams(search).get(PROJECT_ID_PARAM);
  if (routeProjectId !== null) params.set(PROJECT_ID_PARAM, routeProjectId);
  return getShareableAppLink(pathname, rebasePath, params);
}
