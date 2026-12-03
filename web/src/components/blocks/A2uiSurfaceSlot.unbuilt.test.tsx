import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { mutationItem } from "@/a2ui/testFixtures";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";

// Counts imports of the renderer chunk, which a build without A2UI must never make.
const chunk = vi.hoisted(() => ({ loads: 0 }));
vi.mock("@/a2ui/A2uiSurfaceBlock", () => {
  chunk.loads += 1;
  return { default: () => <div data-testid="a2ui-surface" /> };
});

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

describe("A2uiSurfaceSlot in a build without A2UI", () => {
  it("renders the text row even with the a2ui feature on, and never imports the renderer", async () => {
    vi.stubEnv("VITE_OMNIGENT_A2UI", "false");
    vi.resetModules();
    const { A2UI_BUILT } = await import("@/a2ui/built");
    const { A2uiSurfaceSlot } = await import("./A2uiSurfaceSlot");
    const { CapabilitiesProvider } = await import("@/lib/CapabilitiesContext");

    render(
      <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { a2ui: true } }}>
        <A2uiSurfaceSlot item={mutationItem({ revision: 1 })} anchor />
      </CapabilitiesProvider>,
    );

    expect(A2UI_BUILT).toBe(false);
    expect(screen.getByTestId("a2ui-surface-row")).toHaveTextContent("Booking form");
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
    expect(chunk.loads).toBe(0);
  });
});
