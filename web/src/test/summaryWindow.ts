import { fireEvent, screen } from "@testing-library/react";

/** Picks a Factory Summary window as a person does: open its dropdown, then choose a range. */
export function chooseSummaryWindow(trigger: HTMLElement, days: 7 | 30) {
  fireEvent.click(trigger);
  fireEvent.click(screen.getByRole("option", { name: `Last ${days} days` }));
}
