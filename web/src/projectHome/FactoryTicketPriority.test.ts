// Guards the priority domain shared by chips, card metadata and sort discovery.
import { expect, it } from "vitest";
import { isTicketPriority } from "./FactoryTicketPriority";

it.each([
  { name: "missing", value: undefined, accepted: false },
  { name: "none", value: 0, accepted: true },
  { name: "Urgent", value: 1, accepted: true },
  { name: "High", value: 2, accepted: true },
  { name: "Medium", value: 3, accepted: true },
  { name: "Low", value: 4, accepted: true },
  { name: "negative", value: -1, accepted: false },
  { name: "unknown", value: 5, accepted: false },
  { name: "fractional", value: 2.5, accepted: false },
  { name: "NaN", value: NaN, accepted: false },
  { name: "positive infinity", value: Infinity, accepted: false },
  { name: "negative infinity", value: -Infinity, accepted: false },
])("classifies $name priority", ({ value, accepted }) => {
  expect(isTicketPriority(value)).toBe(accepted);
});
