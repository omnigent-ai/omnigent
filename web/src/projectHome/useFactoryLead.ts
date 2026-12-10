import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";

/** The project's Lead identity, shared by every Factory surface that needs it. */
export function useFactoryLead(projectId: string, enabled = true) {
  const identities = useQuery({
    // Keep Lead discovery from making lazy Team/Rules consumers look fully loaded.
    queryKey: [...factoryKeys.identities(projectId), "lead"],
    queryFn: () => listIdentities(projectId),
    enabled,
  });
  return {
    ...identities,
    lead: identities.data?.data.find((identity) => identity.is_lead) ?? null,
  };
}
