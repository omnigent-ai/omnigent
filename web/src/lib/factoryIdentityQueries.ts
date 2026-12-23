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

interface RosterQuery {
  queryKey: readonly unknown[];
}

/** Only the canonical ``[factory, project, identities]`` roster, not the keys extended from it. */
function isRoster({ queryKey }: RosterQuery) {
  const [, , roster] = factoryKeys.identities("");
  return queryKey.length === 3 && queryKey[2] === roster;
}

function holdsSession(page: IdentityPage | undefined, sessionId: string) {
  return Boolean(page?.data.some((role) => role.active_session?.id === sessionId));
}

/** Writes a harness's model report into cached rosters only; it never fetches a team. */
export function updateFactorySessionModel(client: QueryClient, sessionId: string, model: string) {
  const [prefix] = factoryKeys.identities("");
  const updateModel = (previous: IdentityPage | undefined) => {
    if (!previous || !holdsSession(previous, sessionId)) return previous;
    return {
      ...previous,
      data: previous.data.map((role) =>
        role.active_session?.id === sessionId
          ? {
              ...role,
              active_session: { ...role.active_session, model, model_uses_agent_default: false },
            }
          : role,
      ),
    };
  };
  client.setQueriesData<IdentityPage>({ queryKey: [prefix], predicate: isRoster }, updateModel);
  // Reapply reports in arrival order after an in-flight roster writes its fresh data.
  for (const rosterQuery of client.getQueryCache().findAll({
    queryKey: [prefix],
    predicate: (query) =>
      isRoster(query) && holdsSession(query.state.data as IdentityPage | undefined, sessionId),
  })) {
    if (rosterQuery.state.fetchStatus === "idle") continue;
    const reapply = () => {
      client.setQueryData<IdentityPage>(rosterQuery.queryKey, updateModel);
    };
    void rosterQuery.promise?.then(reapply, reapply);
  }
}

/**
 * After a requested model changes, marks the rosters holding that session stale so the
 * server, which knows whether the harness has reported a model, decides what the row shows.
 * Only a mounted Team panel refetches; other cached rosters wait for their next use.
 */
export function refreshFactorySessionRoster(client: QueryClient, sessionId: string) {
  const [prefix] = factoryKeys.identities("");
  void client.invalidateQueries({
    queryKey: [prefix],
    predicate: (query) =>
      isRoster(query) && holdsSession(query.state.data as IdentityPage | undefined, sessionId),
  });
}
