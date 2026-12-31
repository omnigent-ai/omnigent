// Guards priority values accepted by the dropdown and card consumers.
import { expect, it } from "vitest";
import { isTicketPriority } from "./FactoryTicketPriority";

it.each([undefined, -1, 1.5, NaN, 5])("rejects unsupported priority %s", (priority) => {
  expect(isTicketPriority(priority)).toBe(false);
});

it.each([0, 1, 2, 3, 4])("accepts priority %s", (priority) => {
  expect(isTicketPriority(priority)).toBe(true);
});
