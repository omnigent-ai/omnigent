import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";

/** The project's Lead identity, shared by every Factory surface that needs it. */
export function useFactoryLead(projectId: string, enabled = true) {
  const identities = useQuery({
    // The header, Team panel and board must agree on the same current roster.
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
    enabled,
  });
  return {
    ...identities,
    lead: identities.data?.data.find((identity) => identity.is_lead) ?? null,
  };
}
