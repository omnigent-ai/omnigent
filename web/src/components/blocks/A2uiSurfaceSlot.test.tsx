import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { FIXTURE_INSTANCE_ID, mutationItem } from "@/a2ui/testFixtures";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type * as IdentityModule from "@/lib/identity";
import { useChatStore } from "@/store/chatStore";
import {
  fetchMock,
  seedOpenSurfaces,
  seedSessionSnapshot,
  userMessage,
} from "@/store/chatStore.testHarness";

import { A2uiOpenSurfacesBar } from "./A2uiOpenSurfacesBar";
import { A2uiSurfaceSlot } from "./A2uiSurfaceSlot";

// Counts imports of the lazily loaded renderer chunk. The off-flag cases run
// first: once a test loads the chunk, the module cache keeps it loaded.
const chunk = vi.hoisted(() => ({ loads: 0 }));
vi.mock("@/a2ui/A2uiSurfaceBlock", () => {
  chunk.loads += 1;
  return {
    default: ({ instanceId }: { instanceId: string }) => (
      <div data-testid="a2ui-surface">{instanceId}</div>
    ),
  };
});
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

afterEach(cleanup);

const withA2ui = (enabled: boolean) => ({
  ...SERVER_INFO_OFFLINE_FALLBACK,
  features: { a2ui: enabled },
});

describe("A2uiSurfaceSlot behind the a2ui feature", () => {
  it("renders only the text row and never loads the renderer chunk when the feature is off", () => {
    render(
      <CapabilitiesProvider info={withA2ui(false)}>
        <A2uiSurfaceSlot item={mutationItem({ revision: 1 })} anchor />
      </CapabilitiesProvider>,
    );

    expect(screen.getByTestId("a2ui-surface-row")).toHaveTextContent("Booking form");
    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
    expect(chunk.loads).toBe(0);
  });

  // Defense in depth: a feature-off server sends no open_surfaces, but the web must not act on any.
  it("makes no /a2ui/ request and shows no open-surfaces bar for a snapshot when the feature is off", async () => {
    const session = "conv_a2ui_off";
    seedSessionSnapshot(session, [
      userMessage("resp_1", "book a table"),
      mutationItem({ revision: 1 }),
      mutationItem({ revision: 2, instance_id: "out_of_window", messages: [] }),
    ]);
    seedOpenSurfaces(session, [
      {
        instance_id: "out_of_window",
        surface_id: "other",
        anchor_item_id: "item_elsewhere",
        revision: 2,
        title: "Other form",
        producer: { kind: "tool", name: "my-agent" },
        interactive: true,
      },
    ]);
    await useChatStore.getState().switchTo(session);
    const surfaces = useChatStore
      .getState()
      .blocks.flatMap((block) => (block.type === "a2ui_surface" ? [block.item] : []));
    expect(surfaces).toHaveLength(2);

    render(
      <CapabilitiesProvider info={withA2ui(false)}>
        {surfaces.map((item) => (
          <A2uiSurfaceSlot key={item.id} item={item} anchor={item.revision === 1} />
        ))}
        <A2uiOpenSurfacesBar />
      </CapabilitiesProvider>,
    );

    expect(screen.getByTestId("a2ui-surface-row")).toHaveTextContent("Booking form");
    expect(screen.queryByTestId("a2ui-open-surfaces")).toBeNull();
    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
    const a2uiRequests = fetchMock.mock.calls.filter(([input]) => String(input).includes("/a2ui/"));
    expect(a2uiRequests).toEqual([]);
    expect(chunk.loads).toBe(0);
  });

  it("loads the renderer for an anchor when the feature is on", async () => {
    render(
      <CapabilitiesProvider info={withA2ui(true)}>
        <A2uiSurfaceSlot item={mutationItem({ revision: 1 })} anchor />
      </CapabilitiesProvider>,
    );

    expect(await screen.findByTestId("a2ui-surface")).toHaveTextContent(FIXTURE_INSTANCE_ID);
    expect(chunk.loads).toBe(1);
  });

  it("falls back to the text row when the feature turns off after the surface mounted", async () => {
    const item = mutationItem({ revision: 1 });
    const view = render(
      <CapabilitiesProvider info={withA2ui(true)}>
        <A2uiSurfaceSlot item={item} anchor />
      </CapabilitiesProvider>,
    );
    expect(await screen.findByTestId("a2ui-surface")).toBeInTheDocument();

    view.rerender(
      <CapabilitiesProvider info={withA2ui(false)}>
        <A2uiSurfaceSlot item={item} anchor />
      </CapabilitiesProvider>,
    );

    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
    expect(screen.getByTestId("a2ui-surface-row")).toHaveTextContent("Booking form");
  });
});
