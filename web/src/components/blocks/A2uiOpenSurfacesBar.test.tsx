import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FIXTURE_INSTANCE_ID, mutationItem } from "@/a2ui/testFixtures";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { createA2uiSessionIndex, type OpenSurface } from "@/lib/a2uiSurfaces";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

import { A2uiOpenSurfacesBar } from "./A2uiOpenSurfacesBar";

vi.mock("@/a2ui/A2uiSurfaceBlock", () => ({
  default: ({ instanceId }: { instanceId: string }) => (
    <div data-testid="a2ui-surface">{instanceId}</div>
  ),
}));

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

const loadMutations = vi.fn(async () => {});

beforeEach(() => {
  loadMutations.mockClear();
  useChatStore.setState({
    conversationId: "conv_main",
    blocks: [],
    a2uiOpenSurfaces: [openSurface],
    loadA2uiSurfaceMutations: loadMutations,
  });
});
afterEach(cleanup);

const renderBar = () =>
  render(
    <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { a2ui: true } }}>
      <A2uiOpenSurfacesBar />
    </CapabilitiesProvider>,
  );

describe("A2uiOpenSurfacesBar", () => {
  it("pins an open surface whose anchor is outside the loaded window", () => {
    renderBar();

    expect(screen.getByRole("button", { name: "Open form: Booking form" })).toBeInTheDocument();
    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
  });

  it("fetches the surface's mutations and renders it under the bar on click", async () => {
    renderBar();

    const row = screen.getByRole("button", { name: "Open form: Booking form" });
    fireEvent.click(row);

    expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, "conv_main");
    const surface = await screen.findByTestId("a2ui-surface");
    expect(surface).toHaveTextContent(FIXTURE_INSTANCE_ID);
    expect(row).toHaveAttribute("aria-controls", surface.closest("[id]")!.id);
  });

  it("collapses the open form when its row is clicked again", async () => {
    renderBar();
    const row = screen.getByRole("button", { name: "Open form: Booking form" });

    fireEvent.click(row);
    expect(await screen.findByTestId("a2ui-surface")).toBeInTheDocument();
    expect(row).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(row);

    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
    expect(row).toHaveAttribute("aria-expanded", "false");
  });

  it("leaves out display-only surfaces, which have nothing to submit", () => {
    useChatStore.setState({
      a2uiOpenSurfaces: [
        { ...openSurface, producer: { kind: "mcp", name: "weather" }, interactive: false },
      ],
    });

    const { container } = renderBar();

    expect(container).toBeEmptyDOMElement();
  });

  it("collects several open forms under one disclosure", async () => {
    const titles = ["Booking form", "Survey", "Feedback"];
    useChatStore.setState({
      a2uiOpenSurfaces: titles.map((title, position) => ({
        ...openSurface,
        instanceId: `instance_${position}`,
        title,
      })),
    });
    renderBar();
    const disclosure = screen.getByRole("button", { name: "3 open forms" });
    expect(screen.queryByRole("button", { name: /^Open form:/ })).toBeNull();

    fireEvent.click(disclosure);
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("button", { name: /^Open form:/ })).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Open form: Survey" }));
    expect(await screen.findByTestId("a2ui-surface")).toHaveTextContent("instance_1");

    fireEvent.click(disclosure);
    expect(disclosure).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: /^Open form:/ })).toBeNull();
    expect(screen.queryByTestId("a2ui-surface")).toBeNull();
  });

  it("pins a side chat's own forms and fetches them from its session", async () => {
    // The main chat has its own open form, which mustn't show in the side chat's bar.
    useChatStore.setState({
      a2uiOpenSurfaces: [{ ...openSurface, instanceId: "instance_main", title: "Main form" }],
    });
    conversationRegistry.acquire("conv_side").setState({
      blocks: [],
      a2uiOpenSurfaces: [{ ...openSurface, title: "Side form" }],
      a2uiFetchedMutations: [],
      a2uiIndex: createA2uiSessionIndex(),
    });
    render(
      <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { a2ui: true } }}>
        <ConversationScopeContext.Provider value="conv_side">
          <A2uiOpenSurfacesBar />
        </ConversationScopeContext.Provider>
      </CapabilitiesProvider>,
    );

    expect(screen.queryByRole("button", { name: "Open form: Main form" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open form: Side form" }));

    expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, "conv_side");
    expect(await screen.findByTestId("a2ui-surface")).toHaveTextContent(FIXTURE_INSTANCE_ID);
  });

  it("shows nothing once the anchor is in the transcript", () => {
    useChatStore.setState({ blocks: itemsToBlocks([mutationItem({ revision: 1 })]) });

    const { container } = renderBar();

    expect(container).toBeEmptyDOMElement();
  });
});
