import { useMainSession } from "@/hooks/useMainSession";

/**
 * Where the sidebar's logo goes where the server offers Main: the viewer's Main session, or its
 * setup page before they have one. Null otherwise, when the logo opens New session as before.
 */
export function useMainSessionLink(): { to: string } | null {
  const { state } = useMainSession();
  if (state === undefined) return null;
  return {
    to: state.session_id === null ? "/main" : `/c/${encodeURIComponent(state.session_id)}`,
  };
}
