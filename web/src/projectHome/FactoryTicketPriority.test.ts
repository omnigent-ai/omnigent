// Guards unsupported priorities not exercised by the chip and card consumers.
import { expect, it } from "vitest";
import { isTicketPriority } from "./FactoryTicketPriority";

it.each([-1, 1.5, NaN])("rejects unsupported priority %s", (priority) => {
  expect(isTicketPriority(priority)).toBe(false);
});
