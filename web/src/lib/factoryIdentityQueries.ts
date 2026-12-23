import { queryOptions, type QueryClient, type QueryFunctionContext } from "@tanstack/react-query";
import { factoryKeys, listIdentities, type IdentityPage } from "./factoryApi";

function readIdentities({
  queryKey,
  signal,
}: QueryFunctionContext<ReturnType<typeof factoryKeys.identities>>) {
  return listIdentities(queryKey[1], { signal, includeSessions: true });
}

/** Every canonical roster read includes the same optional session summaries. */
export function factoryIdentitiesOptions(projectId: string) {
  return queryOptions({
    queryKey: factoryKeys.identities(projectId),
    queryFn: readIdentities,
  });
}

/** Update only existing rosters; model changes never fetch a team's membership. */
export function updateFactorySessionModel(
  client: QueryClient,
  sessionId: string,
  model: string | null,
  usesAgentDefault = false,
) {
  const [prefix, , roster] = factoryKeys.identities("");
  client.setQueriesData<IdentityPage>(
    { queryKey: [prefix], predicate: ({ queryKey }) => queryKey[2] === roster },
    (previous) => {
      if (!previous?.data.some((role) => role.active_session?.id === sessionId)) return previous;
      return {
        ...previous,
        data: previous.data.map((role) =>
          role.active_session?.id === sessionId
            ? {
                ...role,
                active_session: {
                  ...role.active_session,
                  model,
                  model_uses_agent_default: usesAgentDefault,
                },
              }
            : role,
        ),
      };
    },
  );
}
