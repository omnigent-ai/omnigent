import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { mutationItem } from "@/a2ui/testFixtures";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";

import { A2uiSurfaceSlot } from "./A2uiSurfaceSlot";

// The renderer chunk fails to load once, as on a flaky network, then loads.
const chunk = vi.hoisted(() => ({ attempts: 0 }));
vi.mock("@/a2ui/A2uiSurfaceBlock", () => {
  chunk.attempts += 1;
  if (chunk.attempts === 1) {
    throw new TypeError("Failed to fetch dynamically imported module: /assets/A2uiSurfaceBlock.js");
  }
  return { default: () => <div data-testid="a2ui-surface">surface</div> };
});

afterEach(cleanup);

it("shows the form's row with a Retry when the renderer chunk fails to load", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  render(
    <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { a2ui: true } }}>
      <A2uiSurfaceSlot item={mutationItem({ revision: 1 })} anchor />
    </CapabilitiesProvider>,
  );

  expect(await screen.findByText("Couldn't load this form")).toBeInTheDocument();
  expect(screen.getByText("Booking form")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByTestId("a2ui-surface")).toBeInTheDocument();
});
