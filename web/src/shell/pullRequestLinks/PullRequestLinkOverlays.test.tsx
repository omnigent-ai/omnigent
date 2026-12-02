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
}));

vi.mock("../linkPullRequestAvailability", () => ({
  useLinkPullRequestAvailability: () => state.availability,
}));
// Whether the session in view shows the new page, as its PR tab decides it.
vi.mock("@/pullRequestPage/pullRequestPageRoute", () => ({
  usePullRequestPageRoute: () => state.route,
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
