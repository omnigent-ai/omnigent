import type * as A2uiReactModule from "@a2ui/react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createA2uiSessionIndex, type OpenSurface } from "@/lib/a2uiSurfaces";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { useChatStore } from "@/store/chatStore";

import A2uiSurfaceBlock from "./A2uiSurfaceBlock";
import { FIXTURE_INSTANCE_ID, mutationItem } from "./testFixtures";

// The renderer throws while drawing a surface the processor accepted.
vi.mock("@a2ui/react", async (importOriginal) => ({
  ...(await importOriginal<typeof A2uiReactModule>()),
  A2uiSurface: () => {
    throw new Error("renderer broke");
  },
}));

vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => true }));

afterEach(cleanup);

const openSurface: OpenSurface = {
  instanceId: FIXTURE_INSTANCE_ID,
  surfaceId: "booking",
  revision: 1,
  title: "Booking form",
  producer: { kind: "tool", name: "my-agent" },
  interactive: true,
  consumedComponentIds: [],
  consumedRevision: 1,
};

describe("A2uiSurfaceBlock render errors", () => {
  it("shows the fallback and an Error chip when the renderer throws", async () => {
    // React's dev build rethrows a caught render error to window; keep jsdom from printing it.
    const quiet = (event: ErrorEvent) => event.preventDefault();
    window.addEventListener("error", quiet);
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    useChatStore.setState({
      conversationId: "conv_render_error",
      blocks: itemsToBlocks([mutationItem({ revision: 1 })]),
      a2uiOpenSurfaces: [openSurface],
      a2uiFetchedMutations: [],
      a2uiFetchFailures: [],
      a2uiIndex: createA2uiSessionIndex(),
    });

    render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);

    expect(await screen.findByTestId("a2ui-surface-fallback")).toBeInTheDocument();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Error");
    errors.mockRestore();
    window.removeEventListener("error", quiet);
  });
});
