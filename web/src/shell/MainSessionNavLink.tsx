import type { MouseEvent } from "react";
import { HouseIcon } from "lucide-react";

import { useMainSession } from "@/hooks/useMainSession";
import { useLocation, useParams, useRebasePath } from "@/lib/routing";
import { PrimaryNavLink } from "./PrimaryNavLink";

/**
 * The sidebar's Main row: it opens the viewer's Main session, or its setup page before they
 * have one. Hidden where the server doesn't offer Main.
 */
export function MainSessionNavLink({
  onNavigate,
}: {
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const { state } = useMainSession();
  const { conversationId } = useParams<{ conversationId: string }>();
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  if (state === undefined) return null;
  const sessionId = state.session_id;
  const active =
    pathname === rebasePath("/main") || (sessionId !== null && conversationId === sessionId);
  return (
    <PrimaryNavLink
      to={sessionId === null ? "/main" : `/c/${encodeURIComponent(sessionId)}`}
      label="Main"
      icon={HouseIcon}
      active={active}
      onClick={onNavigate}
      componentId="sidebar.main_session"
      testId="main-session-nav"
    />
  );
}
