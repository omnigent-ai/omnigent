import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { TicketSignOffClient, signOffClientRecord } from "./TicketSignOffClient";

afterEach(cleanup);

describe("the app a sign-off came from", () => {
  it("says quietly when the board or the command-line tool sent it", () => {
    const { container, rerender } = render(
      <TicketSignOffClient payload={{ sign_off: { labels: ["risk-ok"], client: "board" } }} />,
    );
    expect(container).toHaveTextContent("· risk-ok from the board");
    expect(container.querySelector("svg")).toBeNull();
    rerender(
      <TicketSignOffClient
        payload={{ sign_off: { labels: ["approved", "owner-ok"], client: "cli" } }}
      />,
    );
    expect(container).toHaveTextContent("· approved, owner-ok from the command line");
  });

  it("flags one from any other app, saying the app named itself", () => {
    render(
      <TicketSignOffClient
        payload={{ sign_off: { labels: ["product-ok"], client: "unknown", surface: "script" } }}
      />,
    );
    const chip = screen.getByText("product-ok from an unknown app");
    expect(chip).toHaveAttribute("title", expect.stringContaining("a hint, not proof"));
  });

  it("treats an unrecognised client as unknown and ignores events with no sign-off", () => {
    expect(signOffClientRecord({ sign_off: { labels: ["risk-ok"], client: "tablet" } })).toEqual({
      labels: ["risk-ok"],
      client: "unknown",
    });
    expect(signOffClientRecord({ changes: { labels: [] } })).toBeNull();
    expect(signOffClientRecord({ sign_off: { labels: [], client: "board" } })).toBeNull();
    expect(signOffClientRecord({ sign_off: "board" })).toBeNull();
    const { container } = render(<TicketSignOffClient payload={{ gate_labels_added: ["x"] }} />);
    expect(container).toBeEmptyDOMElement();
  });
});
