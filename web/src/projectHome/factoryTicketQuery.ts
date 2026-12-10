// Shared ticket reads preserve refusal cleanup and owner-conflict ordering across views.
import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { factoryKeys, getTicket } from "@/lib/factoryApi";
import { dropDraftsOnRefusal, factoryDraftSender } from "./factoryTicketDrafts";

export function factoryTicketQuery(client: QueryClient, projectId: string, ticketId: string) {
  return queryOptions({
    queryKey: factoryKeys.ticket(projectId, ticketId),
    queryFn: async () => {
      // Keep the reader captured before awaiting, even if the signed-in person changes.
      const reader = factoryDraftSender();
      const ownerReloadKey = factoryKeys.ticketOwnerReload(projectId, ticketId);
      const ownerConflict = client.getQueryData(ownerReloadKey);
      try {
        const ticket = await getTicket(projectId, ticketId);
        // An older in-flight read cannot clear a later conflict.
        if (ownerConflict && client.getQueryData(ownerReloadKey) === ownerConflict)
          client.setQueryData(ownerReloadKey, null);
        return ticket;
      } catch (error) {
        dropDraftsOnRefusal(error, reader, projectId, ticketId);
        throw error;
      }
    },
  });
}
