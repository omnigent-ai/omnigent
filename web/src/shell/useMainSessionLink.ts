import { useMainSession } from "@/hooks/useMainSession";

/**
 * Where the sidebar's logo goes where the server offers Main: the Main page, which reads the
 * viewer's Main session afresh and opens it, or its setup before they have one. Null where Main
 * isn't offered, or the answering server doesn't know it, when the logo opens New session.
 */
export function useMainSessionLink(): { to: string } | null {
  const { available } = useMainSession();
  return available ? { to: "/main" } : null;
}
