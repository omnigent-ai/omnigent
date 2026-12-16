import {
  act,
  cleanup,
  fireEvent,
  render as testingRender,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HostBadge, resolveHostBadge } from "./HostBadge";
import type { Host } from "@/hooks/useHosts";
import {
  SANDBOX_SWITCH_HOST_UNSUPPORTED,
  SESSION_ACTIONS_LOADING,
  SESSION_ACTIONS_UNAVAILABLE,
} from "@/lib/sessionCapabilities";
import type { SandboxLaunchStage } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_a1b2",
    name: "mac-laptop",
    owner: "alice",
    status: "online",
    sandbox_provider: null,
    ...overrides,
  };
}

describe("resolveHostBadge", () => {
  it("returns null when the session is not host-bound", () => {
    expect(resolveHostBadge({ hostId: null, host: undefined, online: null })).toBeNull();
    expect(resolveHostBadge({ hostId: undefined, host: undefined, online: undefined })).toBeNull();
  });

  it("uses the friendly host name and online status for a connected host", () => {
    expect(resolveHostBadge({ hostId: "host_a1b2", host: host(), online: true })).toEqual({
      label: "mac-laptop",
      status: "online",
    });
  });

  it("reports offline status for a connected host", () => {
    expect(resolveHostBadge({ hostId: "host_a1b2", host: host(), online: false })).toEqual({
      label: "mac-laptop",
      status: "offline",
    });
  });

  it("labels a sandbox host by provider, not its managed-* name", () => {
    expect(
      resolveHostBadge({
        hostId: "host_sb",
        host: host({ host_id: "host_sb", name: "managed-abc123", sandbox_provider: "lakebox" }),
        online: true,
      }),
    ).toEqual({ label: "Databricks Sandbox", status: "online" });
  });

  it("falls back to the raw host_id when the host record is unresolved", () => {
    // Shared session on another owner's host, or hosts not loaded yet:
    // there's no name to show, but the session IS host-bound, so the
    // badge must still answer "which host" with the id.
    expect(resolveHostBadge({ hostId: "host_x9", host: undefined, online: true })).toEqual({
      label: "host_x9",
      status: "online",
    });
  });

  it("reports unknown status while liveness is still settling", () => {
    // null = not-host-bound signal from the health stream; undefined =
    // not yet observed. Neither should flash a red 'offline' circle.
    expect(
      resolveHostBadge({ hostId: "host_a1b2", host: host(), online: undefined }),
    ).toMatchObject({ status: "unknown" });
    expect(resolveHostBadge({ hostId: "host_a1b2", host: host(), online: null })).toMatchObject({
      status: "unknown",
    });
  });
});

// Stub the data hooks so the component test drives label/status purely
// from inputs (resolveHostBadge is covered separately above).
const useSessionMock = vi.fn();
const useHostsMock = vi.fn();
const useSessionHostOnlineMock = vi.fn();

vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: (id: string | null | undefined) => useSessionMock(id),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: (opts: unknown) => useHostsMock(opts),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionHostOnline: (id: string | undefined) => useSessionHostOnlineMock(id),
}));
// Stub the switch dialog: it owns its own network/query wiring, so the badge
// test only cares that it is mounted with the session's current binding.
vi.mock("@/shell/SwitchHostDialog", () => ({
  SwitchHostDialog: (props: { sessionId: string; currentHostId: string | null }) => (
    <div
      data-testid="switch-host-dialog"
      data-session-id={props.sessionId}
      data-current-host={props.currentHostId ?? ""}
    />
  ),
}));

let queryClient: QueryClient;
function render(ui: ReactNode) {
  return testingRender(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
}

beforeEach(() => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.stubGlobal(
    "fetch",
    async () => new Response(JSON.stringify({ status: "online", disk_status: null })),
  );
  useSessionMock.mockReset();
  useHostsMock.mockReset();
  useSessionHostOnlineMock.mockReset();
  // Sensible defaults; each test overrides what it cares about.
  useSessionMock.mockReturnValue({
    session: { hostId: "host_a1b2" },
    isLoading: false,
    error: null,
  });
  useHostsMock.mockReturnValue({
    data: [
      {
        host_id: "host_a1b2",
        name: "mac-laptop",
        owner: "alice",
        status: "online",
        sandbox_provider: null,
      },
    ],
  });
  useSessionHostOnlineMock.mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.unstubAllGlobals();
});

describe("HostBadge", () => {
  it.each([
    ["managed snapshot", null],
    ["Arclet host", "arclet"],
    ["Databricks Sandbox host", "lakebox"],
  ])(
    "explains disabled host switching for %s, including keyboard selection",
    async (source, provider) => {
      useSessionMock.mockReturnValue({
        session: {
          hostId: "host_a1b2",
          labels: source === "managed snapshot" ? { "omnigent.host_type": "managed" } : {},
        },
      });
      useHostsMock.mockReturnValue({
        data: provider ? [host({ sandbox_provider: provider })] : [],
      });
      render(<HostBadge sessionId="conv_1" appearance="composer" />);
      fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
      const item = screen.getByRole("menuitem", { name: "Switch host…" });
      expect(item).toHaveAttribute("aria-disabled", "true");
      fireEvent.focus(item);
      await waitFor(() =>
        expect(screen.getByRole("tooltip")).toHaveTextContent(SANDBOX_SWITCH_HOST_UNSUPPORTED),
      );
      fireEvent.click(item);
      fireEvent.keyDown(item, { key: "Enter" });
      fireEvent.keyDown(item, { key: " " });
      expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
      expect(item).toBeInTheDocument();
      expect(screen.getByRole("menu")).toBeInTheDocument();
    },
  );

  it.each([
    ["loading", SESSION_ACTIONS_LOADING],
    ["failed", SESSION_ACTIONS_UNAVAILABLE],
  ])("explains a %s host lookup in the composer menu", async (state, reason) => {
    useHostsMock.mockReturnValue({
      data: undefined,
      isLoading: state === "loading",
      error: state === "failed" ? new Error("Hosts unavailable") : null,
    });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    const item = screen.getByRole("menuitem", { name: "Switch host…" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription(reason);
    fireEvent.focus(item);
    await waitFor(() => expect(screen.getByRole("tooltip")).toHaveTextContent(reason));
    fireEvent.click(item);
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
  });

  it.each(["arclet", "lakebox"])(
    "explains disabled switching on the default %s badge with a keyboard-focusable target",
    async (provider) => {
      useHostsMock.mockReturnValue({ data: [host({ sandbox_provider: provider })] });
      const user = userEvent.setup();
      render(<HostBadge sessionId="conv_1" />);
      const button = screen.getByRole("button", { name: "Switch host…" });
      const target = screen.getByRole("group", { name: "Switch host" });
      expect(button).toBeDisabled();
      expect(target).toHaveAttribute("tabindex", "0");
      expect(screen.getByTestId("host-badge")).not.toHaveAttribute("title");
      await user.tab();
      expect(target).toHaveFocus();
      await waitFor(() =>
        expect(screen.getByRole("tooltip")).toHaveTextContent(SANDBOX_SWITCH_HOST_UNSUPPORTED),
      );
      expect(target).toHaveAccessibleDescription(SANDBOX_SWITCH_HOST_UNSUPPORTED);
      await user.keyboard("{Enter} ");
      expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
    },
  );

  it("preserves the focused menu item when the host lookup enables switching", async () => {
    useHostsMock.mockReturnValue({ data: undefined, isLoading: true });
    const user = userEvent.setup();
    const { rerender } = render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    const item = screen.getByRole("menuitem", { name: "Switch host…" });
    act(() => item.focus());
    expect(item).toHaveAttribute("aria-disabled", "true");
    useHostsMock.mockReturnValue({ data: [host()], isLoading: false });
    rerender(<HostBadge sessionId="conv_1" appearance="composer" />);
    expect(screen.getByRole("menuitem", { name: "Switch host…" })).toHaveFocus();
    expect(item).not.toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("switch-host-dialog")).toBeInTheDocument();
  });

  it("moves focus to the default badge when the host lookup enables switching", async () => {
    useHostsMock.mockReturnValue({ data: undefined, isLoading: true });
    const user = userEvent.setup();
    const { rerender } = render(<HostBadge sessionId="conv_1" />);
    await user.tab();
    expect(screen.getByRole("group", { name: "Switch host" })).toHaveFocus();
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(SESSION_ACTIONS_LOADING),
    );

    useHostsMock.mockReturnValue({ data: [host()], isLoading: false });
    rerender(<HostBadge sessionId="conv_1" />);
    expect(screen.getByRole("button", { name: "mac-laptop, online" })).toHaveFocus();
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("switch-host-dialog")).toBeInTheDocument();
  });

  it("keeps focus and an explanation when the host lookup omits the current host", async () => {
    useHostsMock.mockReturnValue({ data: undefined, isLoading: true });
    const user = userEvent.setup();
    const { rerender } = render(<HostBadge sessionId="conv_1" />);
    await user.tab();
    useHostsMock.mockReturnValue({ data: [], isLoading: false });
    rerender(<HostBadge sessionId="conv_1" />);
    const target = screen.getByRole("group", { name: "Switch host" });
    expect(target).toHaveFocus();
    await waitFor(() => expect(target).toHaveAccessibleDescription(SESSION_ACTIONS_UNAVAILABLE));
    await user.keyboard("{Enter} ");
    expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
  });

  it.each(["status", "composer"] as const)(
    "does not reopen the %s switch dialog after a restriction clears",
    (appearance) => {
      const { rerender } = render(<HostBadge sessionId="conv_1" appearance={appearance} />);
      if (appearance === "composer") {
        fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
        fireEvent.click(screen.getByRole("menuitem", { name: "Switch host…" }));
      } else {
        fireEvent.click(screen.getByTestId("host-badge"));
      }
      expect(screen.getByTestId("switch-host-dialog")).toBeInTheDocument();
      useHostsMock.mockReturnValue({ data: [host({ sandbox_provider: "arclet" })] });
      rerender(<HostBadge sessionId="conv_1" appearance={appearance} />);
      expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
      useHostsMock.mockReturnValue({ data: [host()] });
      rerender(<HostBadge sessionId="conv_1" appearance={appearance} />);
      expect(screen.queryByTestId("switch-host-dialog")).not.toBeInTheDocument();
    },
  );

  it.each(["ordinary", "arclet", "lakebox", "loading", "failed"])(
    "hides switch host in read-only %s sessions",
    (state) => {
      useHostsMock.mockReturnValue(
        state === "loading" || state === "failed"
          ? {
              data: undefined,
              isLoading: state === "loading",
              error: state === "failed" ? new Error("Hosts unavailable") : null,
            }
          : { data: [host({ sandbox_provider: state === "ordinary" ? null : state })] },
      );
      render(<HostBadge sessionId="conv_1" appearance="composer" readOnly />);
      fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Switch host…" })).not.toBeInTheDocument();
    },
  );

  it("explains unavailable switching for a shared host omitted from the host list", () => {
    useHostsMock.mockReturnValue({ data: [] });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    expect(screen.getByText("host_a1b2")).toBeInTheDocument();
    const item = screen.getByRole("menuitem", { name: "Switch host…" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription(SESSION_ACTIONS_UNAVAILABLE);
  });

  it("renders the host name with an online status when reachable", () => {
    render(<HostBadge sessionId="conv_1" />);
    const badge = screen.getByTestId("host-badge");
    // Status is conveyed by the visible name + an sr-only status word
    // (read together as "mac-laptop, online"), with `title` for hover.
    expect(badge.textContent).toBe("mac-laptop, online");
    // Hover copy also advertises the switch affordance the badge now carries.
    expect(badge.getAttribute("title")).toBe("Host mac-laptop, online — click to switch");
  });

  it("labels local hosts as My machines in the composer menu", () => {
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    expect(screen.getByText("My machines")).toBeTruthy();
  });

  it.each([
    ["online", true, false, "Connected"],
    ["offline", false, false, "Disconnected"],
    ["dormant resumable", false, true, "Asleep — wakes on next message"],
    ["unsettled", null, false, "Unknown"],
  ] as const)(
    "shows the %s host's name and connection in the composer tooltip",
    async (_state, online, hostResumable, status) => {
      useSessionMock.mockReturnValue({
        session: { hostId: "host_a1b2", hostResumable },
        isLoading: false,
        error: null,
      });
      useSessionHostOnlineMock.mockReturnValue(online);
      render(<HostBadge sessionId="conv_1" appearance="composer" />);
      const trigger = screen.getByTestId("composer-host-select");
      // The styled tooltip replaces the native title hover.
      expect(trigger).not.toHaveAttribute("title");
      fireEvent.focus(trigger);
      const tooltip = await screen.findByTestId("composer-host-tooltip");
      expect(tooltip).toHaveTextContent("Host: mac-laptop");
      expect(tooltip).toHaveTextContent(`Status: ${status}`);
      for (const key of within(tooltip).getAllByText(/^(Host|Status):$/)) {
        expect(key).toHaveClass("font-semibold");
      }
    },
  );

  it("names an Arclet in the composer tooltip by its own host name", async () => {
    useHostsMock.mockReturnValue({
      data: [host({ name: "omnigent-arclet-1234567890", sandbox_provider: "arclet" })],
    });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.focus(screen.getByTestId("composer-host-select"));
    const tooltip = await screen.findByTestId("composer-host-tooltip");
    expect(tooltip).toHaveTextContent("Host: Arclet Sandbox");
    expect(tooltip).toHaveTextContent("Name: omnigent-arclet-1234567890");
    expect(tooltip).toHaveTextContent("Status: Connected");
  });

  it("keeps another sandbox's managed-* name out of the composer tooltip", async () => {
    useHostsMock.mockReturnValue({
      data: [host({ name: "managed-abc123", sandbox_provider: "lakebox" })],
    });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.focus(screen.getByTestId("composer-host-select"));
    const tooltip = await screen.findByTestId("composer-host-tooltip");
    expect(tooltip).toHaveTextContent("Host: Databricks Sandbox");
    expect(tooltip).not.toHaveTextContent("Name:");
    expect(tooltip).not.toHaveTextContent("managed-abc123");
  });

  it("names no host in the composer tooltip for an unbound session", async () => {
    useSessionMock.mockReturnValue({ session: { hostId: null }, isLoading: false, error: null });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    fireEvent.focus(screen.getByTestId("composer-host-select"));
    const tooltip = await screen.findByTestId("composer-host-tooltip");
    expect(tooltip).toHaveTextContent("Host: None");
    expect(tooltip).not.toHaveTextContent("Status:");
  });

  it.each(["composer", "header"] as const)(
    "opens the host picker from the %s menu when the session has no bindings",
    (appearance) => {
      useSessionMock.mockReturnValue({
        session: { hostId: null, runnerId: null, workspace: null },
        isLoading: false,
        error: null,
      });
      useHostsMock.mockReturnValue({ data: undefined });
      useSessionHostOnlineMock.mockReturnValue(null);
      const { rerender } = render(
        <HostBadge sessionId="conv_1" appearance={appearance} readOnly />,
      );
      const trigger = screen.getByTestId("composer-host-select");
      expect(trigger).toHaveAccessibleName("No host bound");
      fireEvent.pointerDown(trigger, { button: 0 });
      expect(screen.queryByRole("menuitem", { name: "Switch host…" })).not.toBeInTheDocument();
      rerender(<HostBadge sessionId="conv_1" appearance={appearance} />);
      const item = screen.getByRole("menuitem", { name: "Switch host…" });
      expect(item).not.toHaveAttribute("aria-disabled", "true");
      fireEvent.click(item);
      expect(screen.getByTestId("switch-host-dialog")).toHaveAttribute("data-current-host", "");
    },
  );

  it("keeps the composer host tooltip closed while the host menu is open", async () => {
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    const trigger = screen.getByTestId("composer-host-select");
    const settle = () =>
      act(
        () =>
          new Promise<void>((resolve) => {
            setTimeout(resolve, 25);
          }),
      );
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    const menu = screen.getByTestId("composer-host-menu");
    fireEvent.focus(trigger);
    await settle();
    expect(screen.queryByTestId("composer-host-tooltip")).toBeNull();

    // Focus returning to the trigger on close must not reopen it.
    fireEvent.keyDown(menu, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("composer-host-menu")).toBeNull());
    fireEvent.focus(trigger);
    await settle();
    expect(screen.queryByTestId("composer-host-tooltip")).toBeNull();

    // A fresh hover over the trigger's wrapper lets it open again.
    fireEvent.pointerEnter(trigger.parentElement!);
    fireEvent.focus(trigger);
    expect(await screen.findByTestId("composer-host-tooltip")).toBeInTheDocument();
  });

  it("renders nothing when the session is not host-bound", () => {
    useSessionMock.mockReturnValue({ session: { hostId: null }, isLoading: false, error: null });
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.queryByTestId("host-badge")).toBeNull();
  });

  it("labels a sandbox session by provider, requesting sandbox hosts", () => {
    useSessionMock.mockReturnValue({
      session: { hostId: "host_sb" },
      isLoading: false,
      error: null,
    });
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_sb",
          name: "managed-abc123",
          owner: "alice",
          status: "online",
          sandbox_provider: "lakebox",
        },
      ],
    });
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toContain("Databricks Sandbox");
    // The badge must opt into sandbox hosts — the default filtered call
    // would drop this host and the label would regress to the raw id.
    expect(useHostsMock).toHaveBeenCalledWith(expect.objectContaining({ includeSandbox: true }));
  });

  it("falls back to the raw host_id when the host isn't in the list", () => {
    useSessionMock.mockReturnValue({
      session: { hostId: "host_x9" },
      isLoading: false,
      error: null,
    });
    useHostsMock.mockReturnValue({ data: [] });
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toContain("host_x9");
  });

  it("falls back to the host record's status when liveness is unobserved", () => {
    // liveOnline === undefined (stream hasn't reported yet) → trust the
    // stored host.status so an offline record reads offline, not unknown.
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_a1b2",
          name: "mac-laptop",
          owner: "alice",
          status: "offline",
          sandbox_provider: null,
        },
      ],
    });
    useSessionHostOnlineMock.mockReturnValue(undefined);
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("mac-laptop, offline");
  });

  it("lets a live offline signal override a stale 'online' host record", () => {
    // host record says online, but the live stream says the host is down
    // (false). The live signal wins — false must not be discarded.
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_a1b2",
          name: "mac-laptop",
          owner: "alice",
          status: "online",
          sandbox_provider: null,
        },
      ],
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("mac-laptop, offline");
  });

  it("shows unknown (not a stale green) when the stream reports not-host-bound", () => {
    // Shared-session race: the host record says online, but the live
    // stream returns null ("not host-bound"). null must reach the badge
    // as "unknown" rather than falling through to the record's online.
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_a1b2",
          name: "mac-laptop",
          owner: "alice",
          status: "online",
          sandbox_provider: null,
        },
      ],
    });
    useSessionHostOnlineMock.mockReturnValue(null);
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("mac-laptop, status unknown");
  });

  it("keeps the host name while making an offline host clickable to reconnect", () => {
    // The one disconnect shape: name + red dot, never swapped for generic
    // "Host is offline" copy — the user must still read WHICH host dropped —
    // and clicking it opens the reconnect help.
    useSessionHostOnlineMock.mockReturnValue(false);
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" onReconnect={onReconnect} />);
    const badge = screen.getByTestId("host-badge");
    expect(badge.tagName).toBe("BUTTON");
    expect(badge.textContent).toBe("mac-laptop, offline — click to reconnect");
    expect(badge.getAttribute("title")).toBe("Host mac-laptop, offline — click to reconnect");
    fireEvent.click(badge);
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("never offers reconnect for an online host, even when onReconnect is set", () => {
    // onReconnect is wired for every host-bound session; a reachable host has
    // nothing to reconnect. The badge is still clickable — that click switches
    // hosts — but it must never reach onReconnect or show reconnect copy.
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" onReconnect={onReconnect} />);
    const badge = screen.getByTestId("host-badge");
    expect(badge.textContent).toBe("mac-laptop, online");
    fireEvent.click(badge);
    expect(onReconnect).not.toHaveBeenCalled();
    expect(screen.getByTestId("switch-host-dialog")).toBeInTheDocument();
  });

  it("offers reconnect for a dormant resumable managed host", () => {
    // A resumable sandbox host reads offline while stopped; reconnecting
    // asks the server to wake it, as the next message would.
    useSessionMock.mockReturnValue({
      session: { hostId: "host_a1b2", hostResumable: true },
      isLoading: false,
      error: null,
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" onReconnect={onReconnect} />);
    const badge = screen.getByTestId("host-badge");
    expect(badge.textContent).toBe("mac-laptop, offline — click to reconnect");
    fireEvent.click(badge);
    expect(onReconnect).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("switch-host-dialog")).toBeNull();
  });

  it.each([
    ["a disconnected", false],
    ["an asleep", true],
  ])("offers Reconnect host in the composer menu for %s host", (_state, hostResumable) => {
    useSessionMock.mockReturnValue({
      session: { hostId: "host_a1b2", hostResumable },
      isLoading: false,
      error: null,
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={onReconnect} />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Reconnect host" }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
  });

  it("labels a disconnected host beside the composer trigger and reconnects in one click", () => {
    // The trigger is icon-only, so the offline state and its fix must be
    // visible without opening the host menu.
    useSessionHostOnlineMock.mockReturnValue(false);
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={onReconnect} />);
    const chip = screen.getByTestId("composer-host-offline");
    expect(chip).toHaveTextContent(/^Offline\s*·\s*Reconnect$/);
    expect(within(chip).getByTestId("composer-host-select")).toHaveAccessibleName(
      "Host mac-laptop, offline",
    );
    fireEvent.click(within(chip).getByRole("button", { name: "Reconnect host" }));
    expect(onReconnect).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    // The trigger keeps its menu, so Switch host… stays one click away.
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Switch host…" })).toBeInTheDocument();
  });

  it("keeps the same composer host trigger mounted as the reconnect label comes and goes", () => {
    // Remounting the menu as liveness flips would drop focus and strand its open state.
    const onReconnect = vi.fn();
    const badge = () => (
      <HostBadge sessionId="conv_1" appearance="composer" onReconnect={onReconnect} />
    );
    const { rerender } = render(badge());
    const trigger = screen.getByTestId("composer-host-select");
    useSessionHostOnlineMock.mockReturnValue(false);
    rerender(badge());
    expect(screen.getByTestId("composer-host-offline")).toContainElement(trigger);
    useSessionHostOnlineMock.mockReturnValue(true);
    rerender(badge());
    expect(screen.queryByTestId("composer-host-offline")).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-host-select")).toBe(trigger);
  });

  it.each<{
    state: string;
    online: boolean;
    hostResumable?: boolean;
    readOnly?: boolean;
    appearance?: "composer" | "header";
    withReconnect?: boolean;
  }>([
    { state: "an online host", online: true },
    { state: "an asleep resumable host", online: false, hostResumable: true },
    { state: "a read-only viewer", online: false, readOnly: true },
    { state: "the mobile header trigger", online: false, appearance: "header" },
    { state: "a session without a reconnect handler", online: false, withReconnect: false },
  ])(
    "keeps the host trigger icon-only for $state",
    ({
      online,
      hostResumable = false,
      readOnly = false,
      appearance = "composer",
      withReconnect = true,
    }) => {
      useSessionMock.mockReturnValue({
        session: { hostId: "host_a1b2", hostResumable },
        isLoading: false,
        error: null,
      });
      useSessionHostOnlineMock.mockReturnValue(online);
      render(
        <HostBadge
          sessionId="conv_1"
          appearance={appearance}
          readOnly={readOnly}
          onReconnect={withReconnect ? vi.fn() : undefined}
        />,
      );
      expect(screen.getByTestId("composer-host-select")).toBeInTheDocument();
      expect(screen.queryByTestId("composer-host-offline")).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Reconnect host" })).not.toBeInTheDocument();
    },
  );

  it("spins the chip and menu dot while waking an asleep sandbox, then shows it online", async () => {
    useHostsMock.mockReturnValue({
      data: [host({ name: "omnigent-arclet-1234", sandbox_provider: "arclet" })],
    });
    useSessionMock.mockReturnValue({
      session: { hostId: "host_a1b2", hostResumable: true },
      isLoading: false,
      error: null,
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    const { rerender } = render(
      <HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} starting />,
    );
    const trigger = screen.getByTestId("composer-host-select");
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, Starting");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "starting");
    expect(screen.getByTestId("composer-host-status")).toHaveClass("animate-spin");
    fireEvent.focus(trigger);
    expect(await screen.findByTestId("composer-host-tooltip")).toHaveTextContent(
      "Status: Starting",
    );
    fireEvent.pointerDown(trigger, { button: 0 });
    expect(screen.getByTestId("composer-host-menu-status")).toHaveAttribute(
      "data-status",
      "starting",
    );
    expect(screen.queryByRole("menuitem", { name: "Reconnect host" })).not.toBeInTheDocument();

    // Online wins while the wake request is still in flight.
    useSessionHostOnlineMock.mockReturnValue(true);
    rerender(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} starting />);
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, online");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "online");
    expect(screen.getByTestId("composer-host-menu-status")).toHaveAttribute(
      "data-status",
      "online",
    );
  });

  it.each([
    ["offline", false, "offline"],
    ["unsettled", undefined, "unknown"],
    ["online", true, "online"],
  ] as const)(
    "draws the same %s dot in the composer chip and its menu",
    (_state, online, status) => {
      useSessionHostOnlineMock.mockReturnValue(online);
      useHostsMock.mockReturnValue({ data: undefined });
      render(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />);
      fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
      const chipDot = screen.getByTestId("composer-host-status");
      const menuDot = screen.getByTestId("composer-host-menu-status");
      expect(chipDot).toHaveAttribute("data-status", status);
      expect(menuDot).toHaveAttribute("data-status", status);
      expect(menuDot.className).toBe(chipDot.className);
      expect(chipDot).not.toHaveClass("bg-destructive");
    },
  );

  it("renders nothing when onReconnect is set but the session isn't host-bound", () => {
    // The reconnect affordance still gates on there being a host to reconnect
    // to — an unbound session has no badge slot to host it.
    useSessionMock.mockReturnValue({ session: { hostId: null }, isLoading: false, error: null });
    render(<HostBadge sessionId="conv_1" onReconnect={vi.fn()} />);
    expect(screen.queryByTestId("host-badge")).toBeNull();
  });

  it("shows unknown while the host list is still loading", () => {
    // hosts === undefined and no live signal yet: nothing to derive
    // status from → unknown, and the raw id stands in for the name.
    useSessionMock.mockReturnValue({
      session: { hostId: "host_x9" },
      isLoading: false,
      error: null,
    });
    useHostsMock.mockReturnValue({ data: undefined });
    useSessionHostOnlineMock.mockReturnValue(undefined);
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("host_x9, status unknown");
  });

  it("opens the switch dialog on the current binding when the host name is clicked", () => {
    render(<HostBadge sessionId="conv_1" />);
    const badge = screen.getByTestId("host-badge");
    expect(badge.tagName).toBe("BUTTON");
    // Closed dialogs stay unmounted so the badge doesn't run the dialog's
    // host query on every session.
    expect(screen.queryByTestId("switch-host-dialog")).toBeNull();
    fireEvent.click(badge);
    expect(screen.getByTestId("switch-host-dialog").getAttribute("data-current-host")).toBe(
      "host_a1b2",
    );
  });

  it("keeps a sandbox session's badge passive — the server owns its placement", () => {
    useSessionMock.mockReturnValue({
      session: { hostId: "host_sb" },
      isLoading: false,
      error: null,
    });
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_sb",
          name: "managed-abc123",
          owner: "alice",
          status: "online",
          sandbox_provider: "lakebox",
        },
      ],
    });
    render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").tagName).toBe("DIV");
  });

  it("leaves the click on reconnect for an offline host, not the switch", () => {
    // Reconnect has no other entry point in that state, so it keeps the
    // click; the move is offered inside the reconnect dialog instead.
    useHostsMock.mockReturnValue({
      data: [
        {
          host_id: "host_a1b2",
          name: "mac-laptop",
          owner: "alice",
          status: "offline",
          sandbox_provider: null,
        },
      ],
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    const onReconnect = vi.fn();
    render(<HostBadge sessionId="conv_1" onReconnect={onReconnect} />);
    fireEvent.click(screen.getByTestId("host-badge"));
    expect(onReconnect).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("switch-host-dialog")).toBeNull();
  });

  it("doesn't paint a just-switched-to host red with the old host's liveness", () => {
    // Host liveness is keyed by session and polled every ~10s, so right
    // after a switch it still describes the host we left. The session
    // snapshot repoints immediately, so attributing that value to the new
    // host shows a red dot beside a machine that is demonstrably up (it had
    // to be online to be offered as a target at all).
    useHostsMock.mockReturnValue({
      data: [
        { host_id: "host_dead", name: "old-box", owner: "alice", status: "offline" },
        { host_id: "host_live", name: "new-box", owner: "alice", status: "online" },
      ],
    });
    useSessionMock.mockReturnValue({
      session: { hostId: "host_dead" },
      isLoading: false,
      error: null,
    });
    useSessionHostOnlineMock.mockReturnValue(false);
    const { rerender } = render(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("old-box, offline");

    // The switch lands: hostId repoints, but the poll hasn't ticked, so
    // `useSessionHostOnline` still returns the old host's `false`.
    useSessionMock.mockReturnValue({
      session: { hostId: "host_live" },
      isLoading: false,
      error: null,
    });
    rerender(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("new-box, online");

    // Once the poll speaks for the new binding it is authoritative again —
    // including when it reports the new host going down.
    useSessionHostOnlineMock.mockReturnValue(true);
    rerender(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("new-box, online");
    useSessionHostOnlineMock.mockReturnValue(false);
    rerender(<HostBadge sessionId="conv_1" />);
    expect(screen.getByTestId("host-badge").textContent).toBe("new-box, offline");
  });
});

describe("HostBadge during a sandbox launch", () => {
  afterEach(() => useChatStore.setState({ conversationId: null, sandboxStatus: null }));

  function launch(stage: SandboxLaunchStage, hostId: string | null, provider?: string): void {
    useChatStore.setState({
      conversationId: "conv_1",
      sandboxStatus: { stage, error: null, provider },
    });
    useSessionMock.mockReturnValue({ session: { hostId } });
  }

  it.each([
    ["provisioning", "Provisioning sandbox", "starting"],
    ["connecting", "Starting agent", "starting"],
    ["action_required", "Provisioning sandbox", null],
    ["failed", "Sandbox launch failed", null],
  ] as const)("shows a %s sandbox instead of a missing host", (stage, status, dot) => {
    launch(stage, null);
    useHostsMock.mockReturnValue({ data: [] });
    render(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />);
    const trigger = screen.getByTestId("composer-host-select");
    expect(trigger).toHaveAccessibleName(`Host Sandbox, ${status}`);
    expect(screen.getByTestId("composer-host-icon")).toHaveClass("lucide-monitor-cloud");
    if (dot === null) {
      expect(screen.queryByTestId("composer-host-status")).not.toBeInTheDocument();
    } else {
      expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", dot);
    }
    fireEvent.pointerDown(trigger, { button: 0 });
    const menu = screen.getByRole("menu");
    expect(menu).toHaveTextContent("Cloud");
    expect(within(menu).getByRole("menuitem", { name: "Sandbox" })).toBeInTheDocument();
    expect(menu).toHaveTextContent(status);
    expect(menu).not.toHaveTextContent("No host bound");
    expect(menu).not.toHaveTextContent("no host binding");
    expect(screen.queryByRole("menuitem", { name: "Reconnect host" })).not.toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Switch host…" })).not.toBeInTheDocument();
  });

  it("names the launching provider until the bound sandbox's host record loads", () => {
    launch("connecting", "host_sb", "modal");
    useHostsMock.mockReturnValue({ data: [] });
    useSessionHostOnlineMock.mockReturnValue(false);
    const { rerender } = render(<HostBadge sessionId="conv_1" appearance="composer" />);
    const trigger = screen.getByTestId("composer-host-select");
    expect(trigger).toHaveAccessibleName("Host Modal Sandbox, Starting agent");

    useHostsMock.mockReturnValue({
      data: [host({ host_id: "host_sb", name: "managed-sb", sandbox_provider: "modal" })],
    });
    useSessionHostOnlineMock.mockReturnValue(true);
    rerender(<HostBadge sessionId="conv_1" appearance="composer" />);
    expect(trigger).toHaveAccessibleName("Host Modal Sandbox, online");
    expect(screen.getByTestId("composer-host-icon")).toHaveClass("lucide-monitor-cloud");
    expect(screen.getByTestId("composer-host-status")).toBeInTheDocument();
  });

  it("spins a bound sandbox's dot through the server's wake stages, still reconnectable, until online", () => {
    launch("provisioning", "host_a1b2", "arclet");
    useHostsMock.mockReturnValue({ data: [host({ sandbox_provider: "arclet" })] });
    useSessionMock.mockReturnValue({ session: { hostId: "host_a1b2", hostResumable: true } });
    useSessionHostOnlineMock.mockReturnValue(false);
    const { rerender } = render(
      <HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />,
    );
    const trigger = screen.getByTestId("composer-host-select");
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, Provisioning sandbox");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "starting");
    // A server-reported stage can go stale, so Reconnect host stays available.
    fireEvent.pointerDown(trigger, { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Reconnect host" })).toBeInTheDocument();

    useChatStore.setState({ sandboxStatus: { stage: "connecting", error: null } });
    rerender(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />);
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, Starting agent");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "starting");

    // Online wins while the wake request is still in flight.
    useSessionHostOnlineMock.mockReturnValue(true);
    rerender(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} starting />);
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, online");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "online");
  });

  it.each(["action_required", "failed"] as const)(
    "keeps an offline sandbox reconnectable while its launch is %s",
    (stage) => {
      launch(stage, "host_a1b2", "arclet");
      useHostsMock.mockReturnValue({ data: [host({ sandbox_provider: "arclet" })] });
      useSessionMock.mockReturnValue({ session: { hostId: "host_a1b2", hostResumable: true } });
      useSessionHostOnlineMock.mockReturnValue(false);
      render(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />);
      const trigger = screen.getByTestId("composer-host-select");
      expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, offline");
      expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "offline");
      fireEvent.pointerDown(trigger, { button: 0 });
      expect(screen.getByRole("menuitem", { name: "Reconnect host" })).toBeInTheDocument();
    },
  );

  it("doesn't spin a dot for a wake when no host is bound", () => {
    useSessionMock.mockReturnValue({ session: { hostId: null } });
    render(<HostBadge sessionId="conv_1" appearance="composer" starting />);
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName("No host bound");
    expect(screen.getByTestId("composer-host-status")).toHaveAttribute("data-status", "unknown");
  });

  const timedOut = { stage: "failed", error: "Sandbox launch timed out" } as const;
  const approve = { stage: "action_required", details: "Approve the sandbox in Arclet" } as const;

  it.each([
    ["failure", timedOut],
    ["user action", approve],
  ] as const)("spins this tab's wake over an earlier %s", (_stop, before) => {
    useChatStore.setState({ conversationId: "conv_1", sandboxStatus: before });
    useHostsMock.mockReturnValue({ data: [host({ sandbox_provider: "arclet" })] });
    useSessionMock.mockReturnValue({ session: { hostId: "host_a1b2", hostResumable: true } });
    useSessionHostOnlineMock.mockReturnValue(false);
    const { rerender } = render(
      <HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} starting />,
    );
    const trigger = screen.getByTestId("composer-host-select");
    const dot = screen.getByTestId("composer-host-status");
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, Starting");
    expect(dot).toHaveAttribute("data-status", "starting");
    fireEvent.pointerDown(trigger, { button: 0 });
    expect(screen.queryByRole("menuitem", { name: "Reconnect host" })).not.toBeInTheDocument();

    rerender(<HostBadge sessionId="conv_1" appearance="composer" onReconnect={vi.fn()} />);
    expect(trigger).toHaveAccessibleName("Host Arclet Sandbox, offline");
    expect(dot).toHaveAttribute("data-status", "offline");
    expect(screen.getByRole("menuitem", { name: "Reconnect host" })).toBeInTheDocument();
  });

  it("shows a resolved host rather than an earlier failed launch", () => {
    launch("failed", "host_a1b2");
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName(
      "Host mac-laptop, online",
    );
    expect(screen.getByTestId("composer-host-icon")).not.toHaveClass("lucide-monitor-cloud");
  });

  it("ignores another open session's launch", () => {
    launch("provisioning", null);
    useChatStore.setState({ conversationId: "conv_other" });
    render(<HostBadge sessionId="conv_1" appearance="composer" />);
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName("No host bound");
  });
});

describe("HostBadge in a grid cell", () => {
  afterEach(() => useChatStore.setState({ conversationId: null, sandboxStatus: null }));

  it("offers Switch host… and switches that cell's session, not the open one", () => {
    useChatStore.setState({ conversationId: "conv_open" });
    render(<HostBadge sessionId="conv_cell" appearance="composer" />);
    fireEvent.pointerDown(screen.getByTestId("composer-host-select"), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Switch host…" }));
    expect(screen.getByTestId("switch-host-dialog")).toHaveAttribute(
      "data-session-id",
      "conv_cell",
    );
  });

  it("prefers the launch a cell passes in over the open session's own launch", () => {
    // The cell is also the open session, so its store launch would show without the prop.
    useChatStore.setState({
      conversationId: "conv_cell",
      sandboxStatus: { stage: "provisioning", error: null },
    });
    useSessionMock.mockReturnValue({ session: { hostId: null } });
    const { rerender } = render(
      <HostBadge sessionId="conv_cell" appearance="composer" launch={null} />,
    );
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName("No host bound");
    rerender(
      <HostBadge
        sessionId="conv_cell"
        appearance="composer"
        launch={{ stage: "connecting", error: null }}
      />,
    );
    expect(screen.getByTestId("composer-host-select")).toHaveAccessibleName(
      "Host Sandbox, Starting agent",
    );
  });
});
