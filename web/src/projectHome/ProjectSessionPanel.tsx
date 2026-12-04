import { useEffect } from "react";
import { useNavigate } from "@/lib/routing";
import { getSessionSharePath } from "@/lib/shareLink";

/**
 * Keep saved project-panel links working without a second session view. The Factory board
 * passes `onClose` for its own chat panel; this redirect never shows a panel to close.
 */
export function ProjectSessionPanel({ sessionId }: { sessionId: string; onClose?: () => void }) {
  const navigate = useNavigate();
  useEffect(() => {
    void navigate(getSessionSharePath(encodeURIComponent(sessionId)), { replace: true });
  }, [navigate, sessionId]);
  return null;
}
