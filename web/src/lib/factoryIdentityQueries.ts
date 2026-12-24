import { queryOptions, type QueryFunctionContext } from "@tanstack/react-query";
import { factoryKeys, listIdentities } from "./factoryApi";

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
