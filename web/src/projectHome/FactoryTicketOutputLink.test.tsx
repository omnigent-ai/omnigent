// Generic ticket links must open their destination without claiming pull-request status.
import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";

it("renders an external link without pull-request labels", () => {
  const url = "https://tracker.example.test/issues/7?view=full#discussion";
  render(<FactoryTicketOutputLink payload={{ type: "link", url }} />);
  const link = screen.getByRole("link", { name: /tracker.example.test/ });
  expect(link).toHaveAttribute("href", url);
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
  expect(screen.queryByTestId("pr-status-pills")).toBeNull();
  expect(screen.getByText("External link")).toBeInTheDocument();
  expect(screen.queryByText(/pull request/i)).toBeNull();
});
