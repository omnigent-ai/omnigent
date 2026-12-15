// The Factory project a fenced-block card belongs to: that of the session whose reply holds it.

import { useQuery } from "@tanstack/react-query";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { useSession } from "@/hooks/useSession";
import { factoryKeys } from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";

/**
 * The project of the Factory role whose session is shown, and the viewer's read of its
 * settings. `projectId` is `null`, and nothing is read, with Factory off or in any other
 * session; a card then shows its block as code.
 */
export function useFenceCardProject() {
  const featureOn = useFactoryFeature();
  const sessionId = useScopedConversationId();
  const { session, isLoading } = useSession(featureOn ? sessionId : null);
  const projectId =
    featureOn && session?.labels?.["omnigent.project_identity_id"]
      ? (session.projectId ?? null)
      : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  return { projectId, settings, sessionLoading: featureOn && isLoading };
}
