import { useMainSession } from "@/hooks/useMainSession";

/** The Main page where the server offers Main; null, for New session, where it doesn't. */
export function useMainSessionLink(): { to: string } | null {
  const { available } = useMainSession();
  return available ? { to: "/main" } : null;
}
