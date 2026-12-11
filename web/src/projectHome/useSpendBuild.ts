import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { canEditBoard } from "@/lib/factoryApi";
import { buildSpendAttribution, spendKeys, type SpendBuild } from "@/lib/factorySpendApi";
import { ApiError } from "@/lib/sessionsApi";

/**
 * One bounded spend-attribution build step per explicit click. The spend breakdown and the
 * ticket cost share it, so they see the same build progress and refusal.
 */
export function useSpendBuild(
  projectId: string,
  days: number,
  permissionLevel: number,
  active: boolean,
) {
  const client = useQueryClient();
  const refusal = useQuery({
    queryKey: spendKeys.refusal(projectId),
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  const status = useQuery({
    queryKey: spendKeys.build(projectId, days),
    queryFn: skipToken,
    initialData: null as SpendBuild | null,
  });
  function refuse() {
    client.setQueryData(spendKeys.refusal(projectId), true);
    void client.cancelQueries({ queryKey: spendKeys.root(projectId) });
  }
  const canBuild = canEditBoard(permissionLevel) && !refusal.data;
  const build = useMutation({
    mutationFn: async (windowDays: number) => {
      if (!canBuild || !active) throw new Error("Build unavailable");
      return buildSpendAttribution(projectId, windowDays);
    },
    onSuccess: (data, windowDays) => {
      client.setQueryData(spendKeys.build(projectId, windowDays), data);
      void client.invalidateQueries({ queryKey: spendKeys.heads(projectId, windowDays) });
      // A finished build can change every ticket's share; only open ticket costs refetch.
      if (data.complete)
        void client.invalidateQueries({ queryKey: ["factory", projectId, "ticket-spend"] });
    },
    onError: (error) => {
      if (error instanceof ApiError && [401, 404].includes(error.status)) refuse();
    },
  });
  return { canBuild, refused: refusal.data, status: status.data, build, refuse };
}
