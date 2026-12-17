import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { type CommandAvailability, usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  LINK_PULL_REQUEST_COMMAND_LABEL,
  usePullRequestAttachStore,
} from "@/store/pullRequestAttach";

const SERVED_ROUTE = { route: "server", key: "server", served: new Set<string>() };

const state = vi.hoisted(() => ({
  availability: { available: true } as CommandAvailability,
  route: null as unknown,
  /** Whether the session's host is connected. */
  serveable: true as boolean | undefined,
}));

vi.mock("../linkPullRequestAvailability", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useLinkPullRequestAvailability: () => state.availability,
}));
// A server that stores the session's PRs, where linking verifies each PR through the host.
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ session_pull_requests: true }),
}));
vi.mock("@/hooks/useAttachSessionPullRequest", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useSessionHostOffline: () => state.serveable === false,
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", () => ({ useWorkspaceAsleep: () => false }));
vi.mock("@/hooks/useSandboxResume", () => ({ useSandboxResume: () => ({ status: "none" }) }));
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useCachedPullRequestInfo: () => ({ error: null }),
}));
// Whether the session in view shows the new page, as its PR tab decides it.
vi.mock("@/pullRequestPage/pullRequestPageRoute", () => ({
  usePullRequestNewPage: () => (state.route === "loading" ? "loading" : state.route !== null),
}));
// The picker has its own tests; here it only has to be mounted.
vi.mock("../AttachPullRequestDialog", () => ({
  AttachPullRequestDialog: () => <div data-testid="link-picker" />,
}));

import {
  LINK_PULL_REQUEST_PALETTE_SOURCE,
  PullRequestLinkOverlays,
} from "./PullRequestLinkOverlays";

function linkCommand() {
  return usePaletteCommandsStore
    .getState()
    .groups[LINK_PULL_REQUEST_PALETTE_SOURCE]?.commands.find(
      (command) => command.label === LINK_PULL_REQUEST_COMMAND_LABEL,
    );
}

beforeEach(() => {
  state.availability = { available: true };
  state.route = SERVED_ROUTE;
  state.serveable = true;
  usePaletteCommandsStore.setState({ groups: {} });
  usePullRequestAttachStore.setState({ openSessionId: null });
});

afterEach(cleanup);

describe("PullRequestLinkOverlays", () => {
  it("mounts the picker, and ⌘K's Link a pull request… opens it for the session in view", () => {
    const { getByTestId } = render(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(getByTestId("link-picker")).toBeInTheDocument();
    const command = linkCommand()!;
    expect(command.availability).toEqual({ available: true });
    act(() => command.run());
    expect(usePullRequestAttachStore.getState().openSessionId).toBe("conv_1");
  });

  it("lists the command greyed out with the reason linking can't run", () => {
    state.availability = {
      available: false,
      reason: "You need edit access to link pull requests.",
    };
    render(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.availability).toEqual(state.availability);
  });

  it("greys the command out while the host is disconnected, as the panel's button is", () => {
    const { rerender } = render(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.availability).toEqual({ available: true });
    state.serveable = false;
    rerender(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.availability).toEqual({
      available: false,
      reason: "To link a PR, please reconnect the session’s host.",
    });
    // Reconnected, it can link again.
    state.serveable = true;
    rerender(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.availability).toEqual({ available: true });
  });

  it("gives the access reason first when the host is also disconnected", () => {
    state.availability = {
      available: false,
      reason: "You need edit access to link pull requests.",
    };
    state.serveable = false;
    render(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.availability).toEqual(state.availability);
  });

  it.each([
    ["shows the classic page, as on a host without the page's methods", null],
    ["is still being checked", "loading"],
  ])("offers no command while the session %s", (_case, route) => {
    state.route = route;
    const { getByTestId, rerender } = render(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(getByTestId("link-picker")).toBeInTheDocument();
    expect(linkCommand()).toBeUndefined();
    // Once the route resolves to the new page, the command appears.
    state.route = SERVED_ROUTE;
    rerender(<PullRequestLinkOverlays sessionId="conv_1" />);
    expect(linkCommand()!.id).toBe("link-pull-request:conv_1");
  });

  it("offers no command without a session in view, and withdraws it on unmount", () => {
    const { rerender, unmount } = render(<PullRequestLinkOverlays sessionId={undefined} />);
    expect(linkCommand()).toBeUndefined();
    rerender(<PullRequestLinkOverlays sessionId="conv_2" />);
    expect(linkCommand()!.id).toBe("link-pull-request:conv_2");
    unmount();
    expect(linkCommand()).toBeUndefined();
  });
});
