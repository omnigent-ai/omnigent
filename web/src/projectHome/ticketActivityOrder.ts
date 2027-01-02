// Per-device order of a Factory ticket's activity timeline. Oldest first by default.

import { createStoredChoicePreference } from "@/lib/storedChoicePreference";

export type TicketActivityOrder = "oldest" | "newest";

export const TICKET_ACTIVITY_ORDERS: readonly { id: TicketActivityOrder; title: string }[] = [
  { id: "oldest", title: "Oldest first" },
  { id: "newest", title: "Newest first" },
];

export const TICKET_ACTIVITY_ORDER_STORAGE_KEY = "omnigent:factory-ticket-activity-order";

export const ticketActivityOrderPreference = createStoredChoicePreference<TicketActivityOrder>(
  TICKET_ACTIVITY_ORDER_STORAGE_KEY,
  TICKET_ACTIVITY_ORDERS.map((order) => order.id),
  "oldest",
);
