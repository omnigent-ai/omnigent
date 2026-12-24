// Guards assignee reads against missing or null label values from older data.
import { expect, it } from "vitest";
import type { TicketLabel } from "@/lib/factoryApi";
import { ticketAssignee } from "./factoryTicketLabels";

it.each([null, undefined])("ignores an assignee with value %s", (value) => {
  const labels = [{ key: "assignee", value }] as unknown as TicketLabel[];
  expect(ticketAssignee(labels)).toBeNull();
});
