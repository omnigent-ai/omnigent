import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { ServerInfo, SharingMode } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { PermissionsModal, type SharedAutomation } from "./PermissionsModal";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

vi.mock("@/hooks/useSharing", () => ({
  usePublicSharingMaxLevel: () => ({ data: undefined }),
}));

vi.mock("@/lib/permissionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listPermissions: vi.fn(),
  grantPermission: vi.fn(),
  revokePermission: vi.fn(),
  listAutomationPermissions: vi.fn(),
  listWorkflowPermissions: vi.fn(),
  listSpacePermissions: vi.fn(),
  grantSharePermission: vi.fn(),
  revokeSharePermission: vi.fn(),
}));

// The workspace-files toggle reads the session snapshot for its current state
// and PATCHes it. Mock both so the toggle's presence and its write can be
// driven without a live session fetch.
const { fetchSessionMock } = vi.hoisted(() => ({ fetchSessionMock: vi.fn() }));
vi.mock("@/hooks/useSession", () => ({
  useSession: vi.fn(() => ({ session: null, isLoading: false, error: null })),
  // A fresh read of the session, as the file share check makes before it shares anything.
  sessionQueryOptions: (sessionId: string | null) => ({
    queryKey: ["session", sessionId],
    queryFn: () => fetchSessionMock(sessionId),
  }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  updateSession: vi.fn(),
}));

// Stub the QR renderer so tests can assert the encoded deep-link value via a
// data attribute instead of decoding SVG paths. Renders a bare element with no
// text content so it can't accidentally match unrelated text-based assertions.
vi.mock("qrcode.react", () => ({
  QRCodeSVG: (props: { value: string; "aria-label"?: string }) => (
    <svg data-testid="share-qr-code" data-value={props.value} aria-label={props["aria-label"]} />
  ),
}));

// Host config is read-once at render to decide plain-input vs combobox and to
// transform the share link. Mock both getters so we can drive each branch.
vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  setSpaceShareMode: vi.fn(),
}));
vi.mock("@/lib/host", async (importOriginal) => {
  const actual = await importOriginal<typeof host>();
  return {
    ...actual,
    getOmnigentUserSearch: vi.fn(() => undefined),
    getOmnigentTransformShareLink: vi.fn(() => undefined),
  };
});

import * as api from "@/lib/permissionsApi";
import * as host from "@/lib/host";
import { useSession } from "@/hooks/useSession";
import { updateSession } from "@/lib/sessionsApi";
import { setSpaceShareMode } from "@/spaces/api/spaceApi";
import type { Session } from "@/lib/types";

const listMock = vi.mocked(api.listPermissions);
const grantMock = vi.mocked(api.grantPermission);
const revokeMock = vi.mocked(api.revokePermission);
const listAutomationMock = vi.mocked(api.listAutomationPermissions);
const listWorkflowMock = vi.mocked(api.listWorkflowPermissions);
const listSpaceMock = vi.mocked(api.listSpacePermissions);
const grantShareMock = vi.mocked(api.grantSharePermission);
const revokeShareMock = vi.mocked(api.revokeSharePermission);

/** A grants list as the API returns it, optionally naming a managing automation. */
function grantList<T extends api.ShareGrant>(
  permissions: T[],
  managedByAutomation: api.ManagingAutomation | null = null,
): api.GrantList<T> {
  return { permissions, managedByAutomation };
}
const useSessionMock = vi.mocked(useSession);
const updateSessionMock = vi.mocked(updateSession);

/** Minimal session snapshot for the workspace-toggle tests. */
function sessionWith(overrides: Partial<Session>): Session {
  return {
    id: "conv_abc",
    agentId: "ag_owner",
    agentName: "dev",
    runnerId: null,
    status: "idle",
    createdAt: 1_700_000_000,
    title: "s",
    labels: {},
    items: [],
    pendingElicitations: [],
    permissionLevel: 3,
    parentSessionId: null,
    subAgentName: null,
    kind: "default",
    ...overrides,
  } as Session;
}
const userSearchMock = vi.mocked(host.getOmnigentUserSearch);
const transformLinkMock = vi.mocked(host.getOmnigentTransformShareLink);

function createWrapper(
  qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={qc}>
        <TooltipProvider>{children}</TooltipProvider>
      </QueryClientProvider>
    );
  };
}

/** Full OSS ServerInfo with permissive defaults; override per test. */
function serverInfo(overrides: Partial<ServerInfo> = {}): ServerInfo {
  return {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    enabled_connections: [],
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...overrides,
  };
}

/** Wrapper that pins arbitrary ServerInfo overrides via CapabilitiesProvider. */
function createInfoWrapper(overrides: Partial<ServerInfo>) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={qc}>
        <TooltipProvider>
          <CapabilitiesProvider info={serverInfo(overrides)}>{children}</CapabilitiesProvider>
        </TooltipProvider>
      </QueryClientProvider>
    );
  };
}

/** Wrapper that pins the server's sharing policy via CapabilitiesProvider. */
function createSharingWrapper(mode: SharingMode) {
  return createInfoWrapper({ sharing_mode: mode });
}

async function chooseGeneralAccess(name: "No access" | "Read" | "Edit") {
  const trigger = await screen.findByRole("combobox", { name: "General access" });
  await waitFor(() => expect(trigger).toBeEnabled());
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "Enter" });
  fireEvent.click(await screen.findByRole("option", { name }));
}

beforeEach(() => {
  listMock.mockReset();
  grantMock.mockReset();
  revokeMock.mockReset();
  listAutomationMock.mockReset();
  grantShareMock.mockReset();
  revokeShareMock.mockReset();
  vi.mocked(setSpaceShareMode).mockReset();
  // Default: standalone (no host providers). Combobox/transform tests opt in.
  userSearchMock.mockReturnValue(undefined);
  transformLinkMock.mockReturnValue(undefined);
  // Default: no session snapshot, so the workspace-files toggle stays hidden
  // for the existing grant/link tests. The toggle tests opt in below.
  useSessionMock.mockReset();
  useSessionMock.mockReturnValue({ session: null, isLoading: false, error: null });
  updateSessionMock.mockReset();
  updateSessionMock.mockResolvedValue(sessionWith({}));
  fetchSessionMock.mockReset();
});

afterEach(cleanup);

describe("PermissionsModal", () => {
  it.each(["General access", "New user permission", "Permission level for bob@example.com"])(
    "anchors the %s menu below the start of its trigger",
    async (label) => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 2 }]),
      );

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("on"),
      });

      const trigger = await screen.findByRole("combobox", { name: label });
      await waitFor(() => expect(trigger).toBeEnabled());
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });

      const menu = await screen.findByRole("listbox");
      await waitFor(() => {
        expect(menu).toHaveAttribute("data-side", "bottom");
        expect(menu).toHaveAttribute("data-align", "start");
      });
      expect(within(menu).getByRole("option", { name: "Read" })).toBeInTheDocument();

      fireEvent.keyDown(menu, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("listbox")).not.toBeInTheDocument());
      await waitFor(() => expect(trigger).toHaveFocus());
    },
  );

  it("fetches and displays grants when opened", async () => {
    listMock.mockResolvedValue(
      grantList([
        { user_id: "alice@example.com", conversation_id: "conv_abc", level: 3 },
        { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 },
      ]),
    );

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => {
      expect(screen.getByText("alice@example.com")).toBeInTheDocument();
      expect(screen.getByText("bob@example.com")).toBeInTheDocument();
    });
    expect(listMock).toHaveBeenCalledWith("conv_abc");
  });

  it("calls grantPermission with the form values on submit", async () => {
    listMock.mockResolvedValue(grantList([]));
    grantMock.mockResolvedValue({ user_id: "carol", conversation_id: "conv_abc", level: 2 });

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(listMock).toHaveBeenCalled());

    const input = screen.getByPlaceholderText("alice@example.com");
    fireEvent.change(input, { target: { value: "carol@example.com" } });

    const grantBtn = screen.getByRole("button", { name: /grant/i });
    fireEvent.click(grantBtn);

    await waitFor(() => {
      expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol@example.com", 1);
    });
  });

  it("warns when a share went to an address nobody has used, and not otherwise", async () => {
    listMock.mockResolvedValue(grantList([]));
    grantMock.mockResolvedValueOnce({
      user_id: "carol.lee@example.com",
      conversation_id: "conv_abc",
      level: 1,
      new_account: true,
    });

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });
    await waitFor(() => expect(listMock).toHaveBeenCalled());

    const input = screen.getByPlaceholderText("alice@example.com");
    fireEvent.change(input, { target: { value: "carol.lee@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /grant/i }));
    const warning = await screen.findByTestId("share-unknown-grantee");
    expect(warning.textContent).toContain("carol.lee@example.com");

    // A share to someone who has used the app clears it.
    grantMock.mockResolvedValueOnce({
      user_id: "carol@example.com",
      conversation_id: "conv_abc",
      level: 1,
    });
    fireEvent.change(input, { target: { value: "Carol@Example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /grant/i }));
    await waitFor(() => expect(screen.queryByTestId("share-unknown-grantee")).toBeNull());
  });

  it("calls revokePermission when the revoke button is clicked", async () => {
    listMock.mockResolvedValue(
      grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
    );
    revokeMock.mockResolvedValue(undefined);

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());

    const revokeBtn = screen.getByRole("button", { name: /revoke/i });
    fireEvent.click(revokeBtn);

    await waitFor(() => {
      expect(revokeMock).toHaveBeenCalledWith("conv_abc", "bob@example.com");
    });
  });

  it.each([undefined, "report.html"])(
    "updates a grant's level inline without revocation and prepares file sharing (file: %s)",
    async (filePath) => {
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
      );
      grantMock.mockResolvedValue({
        user_id: "bob@example.com",
        conversation_id: "conv_abc",
        level: 2,
      });

      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath={filePath}
          open={true}
          onOpenChange={() => {}}
        />,
        {
          wrapper: createWrapper(),
        },
      );

      await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());

      // The row's permission dropdown shows the current level ("Read") as a
      // combobox; the grant form's level select also shows "Read", so disambiguate
      // by picking the combobox inside bob's row.
      const rowTrigger = screen.getAllByRole("combobox").find((el) => el.textContent === "Read")!;
      rowTrigger.focus();
      fireEvent.keyDown(rowTrigger, { key: "Enter" });
      fireEvent.click(await screen.findByRole("option", { name: "Edit" }));

      await waitFor(() => {
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "bob@example.com", 2);
      });
      // Editing the level must never delete the existing grant.
      expect(revokeMock).not.toHaveBeenCalled();
      if (filePath) {
        await waitFor(() =>
          expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
        );
        expect(grantMock.mock.invocationCallOrder[0]).toBeLessThan(
          updateSessionMock.mock.invocationCallOrder[0],
        );
      } else {
        expect(updateSessionMock).not.toHaveBeenCalled();
      }
    },
  );

  it("renders the owner as non-editable with no revoke control", async () => {
    listMock.mockResolvedValue(
      grantList([
        { user_id: "owner@example.com", conversation_id: "conv_abc", level: 4 },
        { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 },
      ]),
    );

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(screen.getByText("owner@example.com")).toBeInTheDocument());

    // Owner level is fixed text, not a dropdown, and exposes no revoke button.
    expect(screen.getByText("Owner")).toBeInTheDocument();
    const revokeButtons = screen.queryAllByRole("button", { name: /revoke/i });
    expect(revokeButtons).toHaveLength(1); // only bob's row is revocable
    // Exactly one editable permission dropdown (bob); owner has none.
    expect(screen.getAllByRole("combobox")).toHaveLength(3); // general + bob + grant form
  });

  it("toggles public access via grant/revoke of __public__ sentinel", async () => {
    listMock.mockResolvedValue(grantList([]));
    grantMock.mockResolvedValue({ user_id: "__public__", conversation_id: "conv_abc", level: 1 });

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(listMock).toHaveBeenCalled());

    await chooseGeneralAccess("Read");

    await waitFor(() => {
      expect(grantMock).toHaveBeenCalledWith("conv_abc", "__public__", 1);
    });
  });

  it("displays server error messages from failed grant", async () => {
    listMock.mockResolvedValue(grantList([]));
    let failGrant!: () => void;
    grantMock.mockReturnValue(
      new Promise((_resolve, reject) => {
        failGrant = () => reject(new Error("'rice' needs manage permission"));
      }),
    );

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(listMock).toHaveBeenCalled());

    const input = screen.getByPlaceholderText("alice@example.com");
    fireEvent.change(input, { target: { value: "rice" } });
    fireEvent.click(screen.getByRole("button", { name: /grant/i }));

    await waitFor(() => expect(grantMock).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Copy link" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeEnabled();
    failGrant();
    await waitFor(() => {
      expect(screen.getByText("'rice' needs manage permission")).toBeInTheDocument();
    });
  });

  // Regression guard: granting manage (level 3) is backend-only. No level
  // dropdown in the modal may ever offer "Manage" — not the add-grant form
  // and not the per-row level select, regardless of the viewer (owners and
  // managers see the same modal).
  it("never offers Manage in any level dropdown", async () => {
    listMock.mockResolvedValue(
      grantList([
        { user_id: "owner@example.com", conversation_id: "conv_abc", level: 4 },
        { user_id: "mallory@example.com", conversation_id: "conv_abc", level: 3 },
        { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 },
      ]),
    );

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(screen.getByText("mallory@example.com")).toBeInTheDocument());

    // Exactly two dropdowns exist: bob's row + the add-grant form. If this
    // count is 3, the pre-existing manage grant regressed from a fixed label
    // back to an editable (and thus Manage-bearing) select.
    const triggers = screen
      .getAllByRole("combobox")
      .filter((trigger) => trigger.getAttribute("aria-label") !== "General access");
    expect(triggers).toHaveLength(2);
    // The manage grant's level is still visible to the viewer as static text.
    expect(screen.getByText("Manage")).toBeInTheDocument();

    // Only one listbox can be open, so each interaction must finish first.
    /* oxlint-disable no-await-in-loop */
    for (const trigger of triggers) {
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      const listbox = await screen.findByRole("listbox");
      // The full option list is exactly Read and Edit. A "Manage" entry here
      // means the UI re-exposed grantable manage; any other extra entry means
      // a new level was added without deciding whether it's grantable.
      const options = within(listbox).getAllByRole("option");
      expect(options.map((o) => o.textContent)).toEqual(["Read", "Edit"]);
      fireEvent.keyDown(listbox, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("listbox")).not.toBeInTheDocument());
    }
    /* oxlint-enable no-await-in-loop */
  });

  it("does not fetch permissions when closed", () => {
    render(<PermissionsModal sessionId="conv_abc" open={false} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });
    expect(listMock).not.toHaveBeenCalled();
  });

  // Regression: the copy-link button used to copy window.location.href, so
  // sharing from the sidebar 3-dot menu always produced a link to whatever
  // conversation was currently open instead of the one being shared.
  it("copies a link to the shared conversation, not the currently open one", async () => {
    listMock.mockResolvedValue(grantList([]));
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const originalLocation = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        ...originalLocation,
        origin: "https://app.example.com",
        href: "https://app.example.com/c/conv_currently_open",
      },
    });

    try {
      render(
        <PermissionsModal sessionId="conv_being_shared" open={true} onOpenChange={() => {}} />,
        { wrapper: createWrapper() },
      );

      await waitFor(() => expect(listMock).toHaveBeenCalled());

      fireEvent.click(screen.getByRole("button", { name: /copy link/i }));

      await waitFor(() => {
        expect(writeText).toHaveBeenCalledWith("https://app.example.com/c/conv_being_shared");
      });
    } finally {
      Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
    }
  });

  it("uses the host transformShareLink when one is installed", () => {
    // WHY: in the embed the host returns the full absolute URL; the modal must
    // defer to that transform instead of prepending window.location.origin.
    listMock.mockResolvedValue(grantList([]));
    transformLinkMock.mockReturnValue((path: string) => `https://host.example.com/embed#${path}`);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });

    render(<PermissionsModal sessionId="conv_xyz" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    fireEvent.click(screen.getByRole("button", { name: /copy link/i }));

    return waitFor(() => {
      expect(writeText).toHaveBeenCalledWith("https://host.example.com/embed#/c/conv_xyz");
    });
  });

  it.each([
    [
      "denies clipboard write",
      {
        writeText: vi
          .fn()
          .mockRejectedValue(new DOMException("Write permission denied.", "NotAllowedError")),
      },
    ],
    ["is unavailable on an insecure origin", undefined],
  ])("copies the link and confirms when the async clipboard %s", async (_case, clipboard) => {
    listMock.mockResolvedValue(grantList([]));
    const copiedText = vi.fn();
    Object.assign(navigator, { clipboard });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: vi.fn((command: string) => {
        if (command !== "copy") return false;
        const event = new Event("copy", { bubbles: true, cancelable: true }) as ClipboardEvent;
        Object.defineProperty(event, "clipboardData", {
          value: { setData: (_type: string, text: string) => copiedText(text) },
        });
        document.dispatchEvent(event);
        if (!event.defaultPrevented && document.activeElement instanceof HTMLTextAreaElement) {
          copiedText(document.activeElement.value);
        }
        return true;
      }),
    });

    try {
      render(<PermissionsModal sessionId="conv_xyz" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      fireEvent.click(screen.getByRole("button", { name: /copy link/i }));

      expect(await screen.findByRole("button", { name: /copied!/i })).toBeInTheDocument();
      expect(copiedText).toHaveBeenCalledWith(`${window.location.origin}/c/conv_xyz`);
    } finally {
      delete (document as { execCommand?: unknown }).execCommand;
    }
  });

  it.each([undefined, "report.html"])(
    "shows an error when the link cannot be copied (file: %s)",
    async (filePath) => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: true }),
        isLoading: false,
        error: null,
      });
      Object.assign(navigator, { clipboard: undefined });
      Object.defineProperty(document, "execCommand", {
        configurable: true,
        value: vi.fn(() => false),
      });
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      try {
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath={filePath}
            open
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );
        fireEvent.click(
          screen.getByRole("button", { name: filePath ? "Copy file link" : "Copy link" }),
        );

        expect(await screen.findByText(/Could not copy the link/)).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "Copied!" })).toBeNull();
      } finally {
        warn.mockRestore();
        delete (document as { execCommand?: unknown }).execCommand;
      }
    },
  );

  it("surfaces a server error from a failed revoke", async () => {
    // WHY: revoke failures (e.g. insufficient permission) must render the
    // server message via the onError path, mirroring the grant error path.
    listMock.mockResolvedValue(
      grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
    );
    revokeMock.mockRejectedValue(new Error("cannot revoke last owner"));

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: /revoke/i }));

    await waitFor(() => {
      expect(screen.getByText("cannot revoke last owner")).toBeInTheDocument();
    });
  });

  // Overflow regression: DialogContent is a CSS grid, and a long nowrap email
  // used to set the grants section's min-content, pushing every row past the
  // dialog edge. jsdom does no layout, so these tests pin the DOM contract the
  // CSS fix relies on: min-w-0 on the grants grid item, and a truncating row
  // label that keeps the full id reachable via its title tooltip.
  describe("long user id rendering", () => {
    it("caps the grants section's grid min-content (min-w-0)", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
      );

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());
      expect(screen.getByTestId("share-grants")).toHaveClass("min-w-0");
    });

    it("renders a long email as a truncating label with the full id in its title", async () => {
      listMock.mockResolvedValue(
        grantList([
          {
            user_id: "alice.a-very-long-local-part-that-overflows@example.com",
            conversation_id: "conv_abc",
            level: 1,
          },
        ]),
      );

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      const label = await screen.findByText(
        "alice.a-very-long-local-part-that-overflows@example.com",
      );
      // Tail truncation prioritizes the local part (the distinguishing half
      // when every grantee shares one company domain); the title tooltip
      // carries the full id.
      expect(label).toHaveClass("truncate");
      expect(label).toHaveAttribute(
        "title",
        "alice.a-very-long-local-part-that-overflows@example.com",
      );
    });
  });

  // Overflow regression: a `flex-row` footer override forced Copy link,
  // "Open in mobile app", and Done onto one row at every width. On phones the
  // row's min-content exceeds the dialog, and as a min-width:auto grid item it
  // widens the whole dialog grid track, clipping every stretched sibling (the
  // add-grant row's Grant button included) at the dialog's right edge. jsdom
  // does no layout, so pin the class contract: stacked by default, a row only
  // from sm: up.
  describe("footer on a phone-width dialog", () => {
    it("keeps the footer stacked below sm instead of forcing one row", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      await waitFor(() => expect(screen.getByText("No grants yet.")).toBeInTheDocument());
      const footer = document.querySelector('[data-slot="dialog-footer"]');
      expect(footer).toHaveClass("flex-col-reverse", "sm:flex-row", "sm:justify-between");
      expect(footer).not.toHaveClass("flex-row", "justify-between");
    });
  });

  describe("with a host user-search provider (combobox)", () => {
    beforeEach(() => {
      // Install a deterministic searcher so the add-user field upgrades to the
      // suggestion combobox.
      userSearchMock.mockReturnValue(
        vi.fn(async (query: string) =>
          query.startsWith("a")
            ? [
                { userId: "alice@example.com", displayName: "Alice" },
                { userId: "amir@example.com", displayName: "Amir" },
              ]
            : [],
        ),
      );
    });

    it("disables the combobox for a workspace that cannot be shared", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice"
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createSharingWrapper("restricted_read_only") },
      );
      await waitFor(() => expect(listMock).toHaveBeenCalled());

      const input = screen.getByPlaceholderText("alice@example.com");
      expect(input).toHaveAttribute("role", "combobox");
      expect(input).toBeDisabled();
    });

    it("closes open suggestions when the workspace becomes unshareable", async () => {
      listMock.mockResolvedValue(grantList([]));
      const { rerender } = render(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice/project"
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createSharingWrapper("restricted_read_only") },
      );
      const input = screen.getByPlaceholderText("alice@example.com");
      fireEvent.focus(input);
      fireEvent.change(input, { target: { value: "al" } });
      await waitFor(() => expect(screen.getByRole("listbox")).toBeInTheDocument());

      rerender(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice"
          open
          onOpenChange={() => {}}
        />,
      );
      expect(input).toBeDisabled();
      expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    });

    it("renders the field as a combobox and shows suggestions while typing", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalled());

      const input = screen.getByPlaceholderText("alice@example.com");
      // The upgraded field carries role="combobox".
      expect(input).toHaveAttribute("role", "combobox");
      fireEvent.focus(input);
      fireEvent.change(input, { target: { value: "al" } });

      // The host searcher resolves to two matches, rendered as listbox options.
      await waitFor(() => expect(screen.getByRole("listbox")).toBeInTheDocument());
      expect(screen.getByRole("option", { name: /Alice/ })).toBeInTheDocument();
      expect(screen.getByRole("option", { name: /Amir/ })).toBeInTheDocument();
    });

    it("commits a clicked suggestion into the input value", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalled());

      const input = screen.getByPlaceholderText("alice@example.com") as HTMLInputElement;
      fireEvent.focus(input);
      fireEvent.change(input, { target: { value: "al" } });
      await waitFor(() => expect(screen.getByRole("listbox")).toBeInTheDocument());

      // mousedown (not click) so the input isn't blurred before commit.
      fireEvent.mouseDown(screen.getByRole("option", { name: /Alice/ }));
      expect(input.value).toBe("alice@example.com");
    });

    it("shows an empty-state message when the searcher returns no matches", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalled());

      const input = screen.getByPlaceholderText("alice@example.com");
      fireEvent.focus(input);
      // "z..." matches nothing in the stub searcher.
      fireEvent.change(input, { target: { value: "zzz" } });

      await waitFor(() => expect(screen.getByText("No matches")).toBeInTheDocument());
    });
  });

  describe("sharing mode", () => {
    it("off: shows the disabled notice and never fetches grants", async () => {
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("off"),
      });

      expect(
        await screen.findByText("Sharing has been disabled for this Omnigent server."),
      ).toBeInTheDocument();
      // Off short-circuits before the grant-list query and hides all controls.
      expect(listMock).not.toHaveBeenCalled();
      expect(screen.queryByRole("button", { name: /grant/i })).not.toBeInTheDocument();
      expect(screen.queryByRole("switch")).not.toBeInTheDocument();
    });

    it("on: renders the full controls with no disabled/read-only notice", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("on"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(screen.getByRole("button", { name: /grant/i })).toBeInTheDocument();
      expect(
        screen.getByText("Invite others to view or collaborate on this session."),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Please be careful when sharing/)).not.toBeInTheDocument();
      expect(
        screen.queryByText("Sharing has been disabled for this Omnigent server."),
      ).not.toBeInTheDocument();
    });

    it("read_only: shows the read-only notice, keeps Grant, offers only Read", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("read_only"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(
        screen.getByText(
          "This server allows read-only sharing — invite others to view this session.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "Please be careful when sharing. Read access will allow for reading of all session outputs.",
        ),
      ).toBeInTheDocument();
      // Read grants are still allowed, so the Grant control stays.
      expect(screen.getByRole("button", { name: /grant/i })).toBeInTheDocument();
      // The add-form level select must offer only Read (Edit is hidden). With no
      // grants there is exactly one combobox (the add-form select).
      const trigger = screen.getByRole("combobox", { name: "New user permission" });
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      const listbox = await screen.findByRole("listbox");
      const options = within(listbox).getAllByRole("option");
      expect(options.map((o) => o.textContent)).toEqual(["Read"]);
    });

    it("restricted_read_only: presents the same read-only UI when the workspace is unknown", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("restricted_read_only"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(
        screen.getByText(
          "This server allows read-only sharing — invite others to view this session.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "Please be careful when sharing. Read access will allow for reading of all session outputs.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /grant/i })).toBeInTheDocument();
      const trigger = screen.getByRole("combobox", { name: "New user permission" });
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      const listbox = await screen.findByRole("listbox");
      const options = within(listbox).getAllByRole("option");
      expect(options.map((o) => o.textContent)).toEqual(["Read"]);
    });
  });

  describe("workspace restrictions", () => {
    it("allows read-only grants in project directories", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({ conversation_id: "conv_abc", user_id: "bob", level: 1 });
      render(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice/project"
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createSharingWrapper("restricted_read_only") },
      );
      expect(screen.queryByText(/This session's working directory/)).not.toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("User ID"), { target: { value: "bob" } });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "bob", 1));
    });

    it.each(["/home/alice", "/Users/bob", "/var/home/carol", "/root", "/", undefined])(
      "disables new grants and explains the restriction for workspace prop %s",
      async (workspace) => {
        listMock.mockResolvedValue(grantList([]));
        const filePath = workspace === undefined ? "report.html" : undefined;
        useSessionMock.mockReturnValue({
          session: sessionWith({
            workspace: workspace ?? "/home/alice",
            shareWorkspaceFiles: false,
          }),
          isLoading: false,
          error: null,
        });
        render(
          <PermissionsModal
            sessionId="conv_abc"
            workspace={workspace}
            filePath={filePath}
            open
            onOpenChange={() => {}}
          />,
          {
            wrapper: createSharingWrapper("restricted_read_only"),
          },
        );

        const warning = screen.getByText(/This session's working directory/);
        expect(warning).toHaveClass("text-destructive");
        const grantButton = screen.getByRole("button", { name: /grant/i });
        expect(screen.getByLabelText("User ID")).toBeDisabled();
        expect(screen.getByRole("combobox", { name: "New user permission" })).toBeDisabled();
        expect(grantButton).toHaveAccessibleDescription(warning.textContent ?? "");
        // A user id in the field must not re-enable Grant: submitting would be
        // a silent no-op because handleGrant bails out for blocked workspaces.
        fireEvent.change(screen.getByLabelText("User ID"), { target: { value: "bob" } });
        expect(grantButton).toBeDisabled();
        fireEvent.click(grantButton);
        expect(screen.getByRole("combobox", { name: "General access" })).toBeDisabled();
        await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
        expect(grantMock).not.toHaveBeenCalled();
        if (filePath) {
          expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
          expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeDisabled();
          expect(updateSessionMock).not.toHaveBeenCalled();
        }
      },
    );

    it("rejects a form submission once the workspace becomes unshareable", async () => {
      listMock.mockResolvedValue(grantList([]));
      const { rerender } = render(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice/project"
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createSharingWrapper("restricted_read_only") },
      );
      fireEvent.change(screen.getByLabelText("User ID"), { target: { value: "bob" } });
      expect(screen.getByRole("button", { name: /grant/i })).toBeEnabled();

      rerender(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice"
          open
          onOpenChange={() => {}}
        />,
      );
      const grantButton = screen.getByRole("button", { name: /grant/i });
      expect(grantButton).toBeDisabled();
      // Submit the form directly: a disabled button never reaches handleGrant,
      // so this is what exercises its own guard.
      fireEvent.submit(grantButton.closest("form")!);
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(grantMock).not.toHaveBeenCalled();
    });

    it.each(["on", "read_only"] as const)(
      "does not block home directories in %s mode",
      async (mode) => {
        listMock.mockResolvedValue(grantList([]));
        grantMock.mockResolvedValue({ conversation_id: "conv_abc", user_id: "bob", level: 1 });
        render(
          <PermissionsModal
            sessionId="conv_abc"
            workspace="/home/alice"
            open
            onOpenChange={() => {}}
          />,
          {
            wrapper: createSharingWrapper(mode),
          },
        );
        fireEvent.change(screen.getByLabelText("User ID"), { target: { value: "bob" } });
        fireEvent.click(screen.getByRole("button", { name: /grant/i }));
        await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "bob", 1));
        expect(screen.queryByText(/This session's working directory/)).not.toBeInTheDocument();
      },
    );

    it.each([undefined, "report.html"])(
      "keeps existing user and public grants revocable for blocked workspaces (file: %s)",
      async (filePath) => {
        listMock.mockResolvedValue(
          grantList([
            { conversation_id: "conv_abc", user_id: "alice", level: 4 },
            { conversation_id: "conv_abc", user_id: "bob", level: 2 },
            { conversation_id: "conv_abc", user_id: "__public__", level: 1 },
          ]),
        );
        revokeMock.mockResolvedValue(undefined);
        render(
          <PermissionsModal
            sessionId="conv_abc"
            workspace="/home/alice"
            filePath={filePath}
            open
            onOpenChange={() => {}}
          />,
          {
            wrapper: createSharingWrapper("restricted_read_only"),
          },
        );
        fireEvent.click(await screen.findByRole("button", { name: "Revoke access for bob" }));
        await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "bob"));
        await chooseGeneralAccess("No access");
        await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "__public__"));
        expect(grantMock).not.toHaveBeenCalled();
      },
    );
  });

  describe("public access", () => {
    it("hides the Public access toggle when the server disables public sharing", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_enabled: false }),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      // The user-grant UI stays; only the public toggle is gone.
      expect(screen.getByRole("button", { name: /grant/i })).toBeInTheDocument();
      expect(screen.queryByText("General access")).not.toBeInTheDocument();
      expect(screen.queryByRole("switch")).not.toBeInTheDocument();
    });

    it("shows the Public access toggle when public sharing is enabled", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_enabled: true }),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(screen.getByText("General access")).toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: "General access" })).toBeInTheDocument();
    });

    it("grants public Edit only when the server explicitly permits it", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({ user_id: "__public__", conversation_id: "conv_abc", level: 2 });
      render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_max_level: "edit" }),
      });
      await chooseGeneralAccess("Edit");
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "__public__", 2));
    });

    it.each([undefined, "read"] as const)(
      "offers only No access and Read for a %s ceiling",
      async (level) => {
        listMock.mockResolvedValue(grantList([]));
        render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ public_sharing_max_level: level }),
        });
        const trigger = screen.getByRole("combobox", { name: "General access" });
        await waitFor(() => expect(trigger).toBeEnabled());
        trigger.focus();
        fireEvent.keyDown(trigger, { key: "Enter" });
        const listbox = await screen.findByRole("listbox");
        expect(
          within(listbox)
            .getAllByRole("option")
            .map((option) => option.textContent),
        ).toEqual(["No access", "Read"]);
      },
    );

    it("keeps an existing public grant revocable when public sharing is disabled", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "__public__", conversation_id: "conv_abc", level: 2 }]),
      );
      revokeMock.mockResolvedValue(undefined);
      render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_enabled: false }),
      });
      await chooseGeneralAccess("No access");
      await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "__public__"));
    });
  });

  describe("file sharing", () => {
    beforeEach(() => {
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: true }),
        isLoading: false,
        error: null,
      });
    });

    it("leaves workspace files private when the file sharing dialog is only opened", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });
      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath="report.html"
          open
          onOpenChange={() => {}}
        />,
        {
          wrapper: createWrapper(),
        },
      );

      expect(screen.getByRole("note")).toHaveTextContent(
        "including anyone with its link, can read all of its workspace files, not just this one. Sharing this file turns that on.",
      );
      await screen.findByText("No grants yet.");
      expect(updateSessionMock).not.toHaveBeenCalled();
      expect(grantMock).not.toHaveBeenCalled();
    });

    it.each([
      [true, false],
      [false, false],
      [true, true],
    ])(
      "enables workspace files only after a recipient grant succeeds (success: %s, already shared: %s)",
      async (succeeds, workspaceShared) => {
        listMock.mockResolvedValue(grantList([]));
        useSessionMock.mockReturnValue({
          session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: workspaceShared }),
          isLoading: false,
          error: null,
        });
        let finishGrant!: () => void;
        grantMock.mockReturnValue(
          new Promise((resolve, reject) => {
            finishGrant = () => {
              if (succeeds) resolve({ user_id: "carol", conversation_id: "conv_abc", level: 1 });
              else reject(new Error("Grant failed"));
            };
          }),
        );
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.html"
            open
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );
        await screen.findByText("No grants yet.");
        fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
          target: { value: "carol" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Grant" }));

        await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol", 1, true));
        expect(updateSessionMock).not.toHaveBeenCalled();
        expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeDisabled();
        const workspaceToggle = within(screen.getByTestId("share-workspace-files")).getByRole(
          "switch",
        );
        expect(workspaceToggle).toBeDisabled();
        fireEvent.click(workspaceToggle);
        expect(workspaceToggle).toHaveAttribute("aria-checked", String(workspaceShared));
        expect(updateSessionMock).not.toHaveBeenCalled();
        finishGrant();
        if (succeeds && workspaceShared) {
          await waitFor(() =>
            expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""),
          );
          expect(updateSessionMock).not.toHaveBeenCalled();
        } else if (succeeds) {
          await waitFor(() =>
            expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", {
              shareWorkspaceFiles: true,
            }),
          );
          expect(grantMock.mock.invocationCallOrder[0]).toBeLessThan(
            updateSessionMock.mock.invocationCallOrder[0],
          );
        } else {
          expect(await screen.findByText("Grant failed")).toBeInTheDocument();
          expect(updateSessionMock).not.toHaveBeenCalled();
        }
      },
    );

    it("enables file access for an existing viewer without changing the viewer's grant", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "alice", conversation_id: "conv_abc", level: 1 }]),
      );
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });
      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath="report.html"
          open
          onOpenChange={() => {}}
        />,
        {
          wrapper: createWrapper(),
        },
      );
      await screen.findByText("alice");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "alice" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));

      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
      );
      await waitFor(() => expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""));
      expect(grantMock).not.toHaveBeenCalled();
    });

    it("reports that session access remains granted when workspace file sharing fails", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });
      updateSessionMock.mockRejectedValue(new Error("Workspace sharing failed"));
      grantMock.mockResolvedValue({ user_id: "carol", conversation_id: "conv_abc", level: 1 });
      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath="report.html"
          open
          onOpenChange={() => {}}
        />,
        {
          wrapper: createWrapper(),
        },
      );
      await screen.findByText("No grants yet.");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));

      expect(
        await screen.findByText(
          "Session access is granted, but file sharing failed: Workspace sharing failed",
        ),
      ).toBeInTheDocument();
      expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol", 1, true);
      expect(revokeMock).not.toHaveBeenCalled();
    });

    it.each(["/repo", null])(
      "copies immediately and confirms after sharing workspace files (snapshot workspace: %s)",
      async (workspace) => {
        listMock.mockResolvedValue(grantList([]));
        const queryClient = new QueryClient();
        const cached = sessionWith({
          workspace,
          title: "Cached title",
          shareWorkspaceFiles: false,
        });
        if (workspace) queryClient.setQueryData(["session", "conv_abc"], cached);
        useSessionMock.mockReturnValue({
          session: sessionWith({ workspace, shareWorkspaceFiles: false }),
          isLoading: false,
          error: null,
        });
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.assign(navigator, { clipboard: { writeText } });
        let enableFiles!: (session: Session) => void;
        updateSessionMock.mockReturnValue(
          new Promise((resolve) => {
            enableFiles = resolve;
          }),
        );
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.html"
            open
            onOpenChange={() => {}}
          />,
          {
            wrapper: createWrapper(queryClient),
          },
        );
        fireEvent.click(screen.getByRole("button", { name: "Copy file link" }));

        expect(writeText).toHaveBeenCalled();
        await waitFor(() =>
          expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
        );
        expect(screen.queryByRole("button", { name: "Copied!" })).toBeNull();
        enableFiles(
          sessionWith({ workspace, title: "Stale response title", shareWorkspaceFiles: true }),
        );
        expect(await screen.findByRole("button", { name: "Copied!" })).toBeInTheDocument();
        if (workspace) {
          expect(queryClient.getQueryData(["session", "conv_abc"])).toEqual({
            ...cached,
            shareWorkspaceFiles: true,
          });
        } else {
          expect(queryClient.getQueryData(["session", "conv_abc"])).toBeUndefined();
        }
      },
    );

    it.each([
      [true, false],
      [false, false],
      [false, true],
    ])(
      "reports copy and preparation outcomes (copy succeeds: %s, preparation succeeds: %s)",
      async (copySucceeds, preparationSucceeds) => {
        listMock.mockResolvedValue(grantList([]));
        useSessionMock.mockReturnValue({
          session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
          isLoading: false,
          error: null,
        });
        let finishPreparation!: () => void;
        updateSessionMock.mockReturnValue(
          new Promise<Session>((resolve, reject) => {
            finishPreparation = () => {
              if (preparationSucceeds)
                resolve(sessionWith({ workspace: "/repo", shareWorkspaceFiles: true }));
              else reject(new Error("Workspace sharing failed"));
            };
          }),
        );
        const writeText = vi.fn();
        if (copySucceeds) writeText.mockResolvedValue(undefined);
        else writeText.mockRejectedValue(new Error("Clipboard unavailable"));
        Object.assign(navigator, { clipboard: { writeText } });
        Object.defineProperty(document, "execCommand", {
          configurable: true,
          value: vi.fn(() => false),
        });
        const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
        try {
          render(
            <PermissionsModal
              sessionId="conv_abc"
              filePath="report.html"
              open
              onOpenChange={() => {}}
            />,
            { wrapper: createWrapper() },
          );
          fireEvent.click(screen.getByRole("button", { name: "Copy file link" }));

          expect(writeText).toHaveBeenCalled();
          await waitFor(() => expect(updateSessionMock).toHaveBeenCalled());
          expect(screen.queryByText(/Could not copy|Link copied/)).toBeNull();
          finishPreparation();
          if (copySucceeds) {
            expect(
              await screen.findByText(/Link copied, but file sharing failed/),
            ).toHaveTextContent("Workspace sharing failed");
          } else if (preparationSucceeds) {
            expect(
              await screen.findByText(/Could not copy the link.*Workspace files are shared/),
            ).toBeInTheDocument();
          } else {
            expect(
              await screen.findByText(/Could not copy the link, and file sharing failed/),
            ).toHaveTextContent("Workspace sharing failed");
          }
          expect(screen.queryByRole("button", { name: "Copied!" })).toBeNull();
          if (!preparationSucceeds) {
            expect(warn).toHaveBeenCalledWith("Failed to prepare file share", expect.any(Error));
          }
          if (!copySucceeds) {
            expect(warn).toHaveBeenCalledWith(
              "Failed to copy link to clipboard",
              expect.any(Error),
            );
          }
        } finally {
          warn.mockRestore();
          delete (document as { execCommand?: unknown }).execCommand;
        }
      },
    );

    it.each([true, false])(
      "shows the mobile QR code only after workspace preparation succeeds (success: %s)",
      async (succeeds) => {
        listMock.mockResolvedValue(grantList([]));
        useSessionMock.mockReturnValue({
          session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
          isLoading: false,
          error: null,
        });
        let finishPreparation!: () => void;
        updateSessionMock.mockReturnValue(
          new Promise<Session>((resolve, reject) => {
            finishPreparation = () => {
              if (succeeds) resolve(sessionWith({ workspace: "/repo", shareWorkspaceFiles: true }));
              else reject(new Error("Workspace sharing failed"));
            };
          }),
        );
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.html"
            open
            onOpenChange={() => {}}
          />,
          {
            wrapper: createWrapper(),
          },
        );
        fireEvent.click(screen.getByRole("button", { name: "Open in mobile app" }));

        await waitFor(() =>
          expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
        );
        expect(screen.queryByTestId("share-qr-code")).toBeNull();
        finishPreparation();
        if (succeeds) {
          expect(await screen.findByTestId("share-qr-code")).toBeInTheDocument();
        } else {
          expect(await screen.findByText("Workspace sharing failed")).toBeInTheDocument();
          expect(screen.queryByTestId("share-qr-code")).toBeNull();
        }
      },
    );

    it.each([true, false])(
      "enables workspace files only after a general Read grant succeeds (success: %s)",
      async (succeeds) => {
        listMock.mockResolvedValue(grantList([]));
        if (succeeds) {
          grantMock.mockResolvedValue({
            user_id: "__public__",
            conversation_id: "conv_abc",
            level: 1,
          });
        } else {
          grantMock.mockRejectedValue(new Error("Grant failed"));
        }
        useSessionMock.mockReturnValue({
          session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
          isLoading: false,
          error: null,
        });
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.html"
            open
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );
        await chooseGeneralAccess("Read");

        if (succeeds) {
          await waitFor(() =>
            expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", {
              shareWorkspaceFiles: true,
            }),
          );
          expect(grantMock.mock.invocationCallOrder[0]).toBeLessThan(
            updateSessionMock.mock.invocationCallOrder[0],
          );
        } else {
          expect(await screen.findByText("Grant failed")).toBeInTheDocument();
          expect(updateSessionMock).not.toHaveBeenCalled();
        }
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "__public__", 1);
      },
    );

    it.each([null, new Error("Could not load the session")])(
      "keeps grants revocable while file sharing waits for the session (error: %s)",
      async (sessionError) => {
        listMock.mockResolvedValue(
          grantList([
            { user_id: "bob", conversation_id: "conv_abc", level: 1 },
            { user_id: "__public__", conversation_id: "conv_abc", level: 1 },
          ]),
        );
        revokeMock.mockResolvedValue(undefined);
        useSessionMock.mockReturnValue({
          session: null,
          isLoading: !sessionError,
          error: sessionError,
        });
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.html"
            open
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );
        await screen.findByText("bob");
        fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
          target: { value: "carol" },
        });

        expect(screen.getByRole("button", { name: "Grant" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeDisabled();
        expect(screen.getByRole("combobox", { name: "Permission level for bob" })).toBeDisabled();
        if (sessionError) expect(screen.getByText(sessionError.message)).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Revoke access for bob" }));
        await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "bob"));
        await chooseGeneralAccess("No access");
        await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "__public__"));
        expect(grantMock).not.toHaveBeenCalled();
        expect(updateSessionMock).not.toHaveBeenCalled();
      },
    );

    it("explains session access and grants new recipients read access", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({ user_id: "carol", conversation_id: "conv_abc", level: 1 });

      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath="artifacts/report.html"
          open={true}
          onOpenChange={() => {}}
        />,
        { wrapper: createWrapper() },
      );

      expect(screen.getByRole("heading", { name: "Share this file" })).toBeInTheDocument();
      expect(
        within(screen.getByRole("note")).getByText(
          "Shares the entire session and all workspace files",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("note")).toHaveTextContent(
        "Everyone with view access to this session, including anyone with its link, can read all of its workspace files, not just this one. Includes all messages. New invites default to read-only; existing permissions stay.",
      );
      expect(screen.getByRole("button", { name: "Copy file link" })).toBeEnabled();
      expect(
        within(screen.getByTestId("share-workspace-files")).getByText("artifacts/report.html"),
      ).toBeInTheDocument();
      await waitFor(() => expect(screen.getByText("No grants yet.")).toBeInTheDocument());
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol", 1, true));
    });

    it.each([1, 2, 3, 4])(
      "preserves an existing level %i grant when sharing a file",
      async (level) => {
        listMock
          .mockResolvedValueOnce(grantList([]))
          .mockResolvedValue(
            grantList([{ user_id: "alice@example.com", conversation_id: "conv_abc", level }]),
          );

        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.md"
            open={true}
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );

        await screen.findByText("No grants yet.");
        fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
          target: { value: "alice@example.com" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Grant" }));
        await waitFor(() =>
          expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""),
        );
        expect(grantMock).not.toHaveBeenCalled();
        expect(revokeMock).not.toHaveBeenCalled();
      },
    );

    it.each([
      [false, true],
      [true, true],
      [true, false],
    ])(
      "waits for fresh permissions before granting file access (cached: %s, refresh succeeds: %s)",
      async (cached, succeeds) => {
        const queryClient = new QueryClient({
          defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
        });
        if (cached) queryClient.setQueryData(["permissions", "conv_abc"], grantList([]));
        let finishPermissions!: () => void;
        listMock.mockImplementation(
          () =>
            new Promise((resolve, reject) => {
              finishPermissions = () => {
                if (succeeds) {
                  resolve(
                    grantList([
                      { user_id: "alice@example.com", conversation_id: "conv_abc", level: 3 },
                    ]),
                  );
                } else {
                  reject(new Error("Could not refresh permissions"));
                }
              };
            }),
        );
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath="report.md"
            open={true}
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper(queryClient) },
        );

        const input = screen.getByPlaceholderText("alice@example.com");
        const grantButton = screen.getByRole("button", { name: "Grant" });
        fireEvent.change(input, { target: { value: "alice@example.com" } });
        if (!cached) {
          expect(grantButton).toBeDisabled();
          finishPermissions();
          await screen.findByText("alice@example.com");
        }
        fireEvent.click(grantButton);
        await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
        expect(grantButton).toBeDisabled();
        expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
        expect(grantMock).not.toHaveBeenCalled();
        expect(updateSessionMock).not.toHaveBeenCalled();

        finishPermissions();
        if (succeeds) {
          await waitFor(() => expect(input).toHaveValue(""));
        } else {
          expect(await screen.findByText("Could not refresh permissions")).toBeInTheDocument();
          expect(input).toHaveValue("alice@example.com");
        }
        expect(grantMock).not.toHaveBeenCalled();
        expect(revokeMock).not.toHaveBeenCalled();
      },
    );

    it("copies an encoded fullscreen file link without current viewer parameters", async () => {
      listMock.mockResolvedValue(grantList([]));
      const filePath = "artifacts/财务 report #1 & + %.html";
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.assign(navigator, { clipboard: { writeText } });
      const original = window.location;
      Object.defineProperty(window, "location", {
        configurable: true,
        value: {
          ...original,
          origin: "https://app.example.com",
          href: "https://app.example.com/c/other?file=old&diff=1&comment=stale&view=terminal",
        },
      });
      try {
        render(
          <PermissionsModal
            sessionId="conv_abc"
            filePath={filePath}
            open={true}
            onOpenChange={() => {}}
          />,
          { wrapper: createWrapper() },
        );
        fireEvent.click(screen.getByRole("button", { name: /copy file link/i }));
        await waitFor(() => expect(writeText).toHaveBeenCalled());
        const link = new URL(writeText.mock.calls[0][0]);
        expect(link.origin).toBe("https://app.example.com");
        expect(link.pathname).toBe("/c/conv_abc");
        expect([...link.searchParams]).toEqual([
          ["file", filePath],
          ["fullscreen", "1"],
        ]);
        expect(grantMock).not.toHaveBeenCalled();
      } finally {
        Object.defineProperty(window, "location", { configurable: true, value: original });
      }
    });

    it("rebases and transforms file links and preserves the file target in the app QR code", async () => {
      listMock.mockResolvedValue(grantList([]));
      const filePath = "artifacts/report #1.html";
      const query = new URLSearchParams({ file: filePath, fullscreen: "1" }).toString();
      const transform = vi.fn((path: string) => `https://host.example.com:8443/embed#${path}`);
      transformLinkMock.mockReturnValue(transform);
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.assign(navigator, { clipboard: { writeText } });

      render(
        <RoutingProvider value={basenamedRouting("/workspace/omni")}>
          <PermissionsModal
            sessionId="conv_abc"
            filePath={filePath}
            open={true}
            onOpenChange={() => {}}
          />
        </RoutingProvider>,
        { wrapper: createWrapper() },
      );

      fireEvent.click(screen.getByRole("button", { name: /copy file link/i }));
      await waitFor(() => {
        expect(writeText).toHaveBeenCalledWith(
          `https://host.example.com:8443/embed#/workspace/omni/c/conv_abc?${query}`,
        );
      });
      expect(transform).toHaveBeenCalledWith("/workspace/omni/c/conv_abc");
      fireEvent.click(screen.getByRole("button", { name: /open in mobile app/i }));
      expect(await screen.findByTestId("share-qr-code")).toHaveAttribute(
        "data-value",
        `omnigent://host.example.com:8443/c/conv_abc?${query}`,
      );
    });
  });

  describe("file sharing that can't turn workspace files on", () => {
    const shared = (shareWorkspaceFiles: boolean) =>
      sessionWith({ workspace: "/repo", shareWorkspaceFiles });

    /** The dialog as Share file opens it, with the snapshot `cached` and the server's `fresh` one. */
    async function renderFileShare({ cached, fresh }: { cached: boolean; fresh: boolean }) {
      listMock.mockResolvedValue(
        grantList([{ user_id: "alice", conversation_id: "conv_abc", level: 1 }]),
      );
      useSessionMock.mockReturnValue({ session: shared(cached), isLoading: false, error: null });
      fetchSessionMock.mockResolvedValue(shared(fresh));
      grantMock.mockResolvedValue({ user_id: "carol", conversation_id: "conv_abc", level: 1 });
      render(
        <PermissionsModal
          sessionId="conv_abc"
          filePath="report.html"
          enablesWorkspaceSharing={false}
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createWrapper() },
      );
      await screen.findByText("alice");
    }

    const NOT_SHARED =
      "Workspace files aren't shared. Turn on Workspace files in this session's Share dialog to share this file.";

    it("grants nothing, by invite, level change or General access, once the files aren't shared", async () => {
      await renderFileShare({ cached: true, fresh: false });
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));
      expect(await screen.findByText(NOT_SHARED)).toBeInTheDocument();

      const level = screen.getByRole("combobox", { name: "Permission level for alice" });
      level.focus();
      fireEvent.keyDown(level, { key: "Enter" });
      fireEvent.click(await screen.findByRole("option", { name: "Edit" }));
      await chooseGeneralAccess("Read");

      await waitFor(() => expect(fetchSessionMock).toHaveBeenCalledTimes(3));
      expect(grantMock).not.toHaveBeenCalled();
      expect(updateSessionMock).not.toHaveBeenCalled();
    });

    it("rereads the session on Copy, and says the copied link won't open until files are shared", async () => {
      Object.assign(navigator, { clipboard: { writeText: vi.fn(() => Promise.resolve()) } });
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      try {
        await renderFileShare({ cached: true, fresh: false });
        fireEvent.click(screen.getByRole("button", { name: "Copy file link" }));
        expect(
          await screen.findByText(
            "Link copied, but it won't open for anyone else until Workspace files is turned on in this session's Share dialog.",
          ),
        ).toBeInTheDocument();
        expect(fetchSessionMock).toHaveBeenCalledWith("conv_abc");
        expect(updateSessionMock).not.toHaveBeenCalled();
      } finally {
        warn.mockRestore();
      }
    });

    it("offers no link while the snapshot says the files aren't shared", async () => {
      await renderFileShare({ cached: false, fresh: false });
      expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeDisabled();
    });

    it("shares once the files are shared, even where the snapshot hadn't caught up", async () => {
      await renderFileShare({ cached: false, fresh: true });
      expect(screen.getByRole("note")).toHaveTextContent(NOT_SHARED);
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol", 1, true));
      expect(updateSessionMock).not.toHaveBeenCalled();
    });

    const workspaceSwitch = () =>
      within(screen.getByTestId("share-workspace-files")).getByRole("switch");

    it("lets its switch stop sharing workspace files, but never turn them back on", async () => {
      updateSessionMock.mockImplementation(async (_id, { shareWorkspaceFiles }) =>
        shared(shareWorkspaceFiles === true),
      );
      await renderFileShare({ cached: true, fresh: true });
      fireEvent.click(workspaceSwitch());
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: false }),
      );
      // The dialog's own snapshot now says off; the switch stays put.
      useSessionMock.mockReturnValue({ session: shared(false), isLoading: false, error: null });
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      await waitFor(() => expect(workspaceSwitch()).toBeDisabled());
      expect(screen.getByText("Turn this on in this session's Share dialog")).toBeInTheDocument();
      fireEvent.click(workspaceSwitch());
      expect(updateSessionMock).toHaveBeenCalledTimes(1);
    });

    it("can't turn workspace files back on after a fresh read finds them turned off", async () => {
      await renderFileShare({ cached: true, fresh: false });
      // The switch is live while the snapshot says shared; the fresh read on Grant says not.
      useSessionMock.mockReturnValue({ session: shared(false), isLoading: false, error: null });
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));
      expect(await screen.findByText(NOT_SHARED)).toBeInTheDocument();
      expect(workspaceSwitch()).toBeDisabled();
      fireEvent.click(workspaceSwitch());
      expect(updateSessionMock).not.toHaveBeenCalled();
      expect(grantMock).not.toHaveBeenCalled();
    });

    it("says so when it can't read the session, and opens no mobile link", async () => {
      await renderFileShare({ cached: true, fresh: true });
      fetchSessionMock.mockRejectedValue(new Error("Service unavailable"));
      fireEvent.click(screen.getByRole("button", { name: "Open in mobile app" }));
      expect(
        await screen.findByText(
          "Couldn't check whether workspace files are shared: Service unavailable",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("share-qr-code")).toBeNull();
      expect(updateSessionMock).not.toHaveBeenCalled();
    });

    it("reads the session once for each grant", async () => {
      await renderFileShare({ cached: true, fresh: true });
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Grant" }));
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol", 1, true));
      await waitFor(() => expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""));
      expect(fetchSessionMock).toHaveBeenCalledTimes(1);
      expect(updateSessionMock).not.toHaveBeenCalled();
    });

    it("opens no mobile link once the files aren't shared", async () => {
      await renderFileShare({ cached: true, fresh: false });
      fireEvent.click(screen.getByRole("button", { name: "Open in mobile app" }));
      expect(await screen.findByText(NOT_SHARED)).toBeInTheDocument();
      expect(screen.queryByTestId("share-qr-code")).toBeNull();
      expect(updateSessionMock).not.toHaveBeenCalled();
    });
  });

  describe("share QR code", () => {
    // The QR encodes an `omnigent://<host>/c/<id>` deep link (the same scheme
    // the desktop shell's deep-link handler parses — see electron/src/deepLink.js).
    // Pin the host resolution against the standalone origin and the embedded
    // host transform so the encoded value stays correct in both contexts.

    // jsdom's window.location is a non-configurable property; override it on a
    // plain object so `getShareableLink`/`getDeepLink` see the test origin. Awaits
    // the body so re-renders triggered during the test (e.g. the permissions
    // query resolving) still see the overridden origin before it's restored.
    async function withLocation(origin: string, fn: () => Promise<void> | void): Promise<void> {
      const original = window.location;
      Object.defineProperty(window, "location", {
        configurable: true,
        value: { ...original, origin },
      });
      try {
        await fn();
      } finally {
        Object.defineProperty(window, "location", { configurable: true, value: original });
      }
    }

    it("encodes the omnigent:// deep link for the session from the server origin", async () => {
      listMock.mockResolvedValue(grantList([]));

      await withLocation("https://app.example.com", async () => {
        render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
          wrapper: createWrapper(),
        });

        await waitFor(() => expect(listMock).toHaveBeenCalled());
        // The QR is hidden until the user clicks "Open in mobile app".
        expect(screen.queryByTestId("share-qr-code")).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: /open in mobile app/i }));
        const qr = await screen.findByTestId("share-qr-code");
        expect(qr).toHaveAttribute("data-value", "omnigent://app.example.com/c/conv_abc");
      });
    });

    it("includes the port in the host when non-default", async () => {
      // Mirrors the deep-link convention: `omnigent://localhost:8000/c/<id>`.
      listMock.mockResolvedValue(grantList([]));

      await withLocation("http://localhost:8000", async () => {
        render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
          wrapper: createWrapper(),
        });

        await waitFor(() => expect(listMock).toHaveBeenCalled());
        fireEvent.click(screen.getByRole("button", { name: /open in mobile app/i }));
        const qr = await screen.findByTestId("share-qr-code");
        expect(qr).toHaveAttribute("data-value", "omnigent://localhost:8000/c/conv_abc");
      });
    });

    it("derives the host from the host transformShareLink in the embed", async () => {
      // In the embed the host transform returns the full absolute URL; the QR
      // must take its host from that URL, not window.location.origin.
      listMock.mockResolvedValue(grantList([]));
      transformLinkMock.mockReturnValue((path: string) => `https://host.example.com/embed#${path}`);

      render(<PermissionsModal sessionId="conv_xyz" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      fireEvent.click(screen.getByRole("button", { name: /open in mobile app/i }));
      const qr = await screen.findByTestId("share-qr-code");
      expect(qr).toHaveAttribute("data-value", "omnigent://host.example.com/c/conv_xyz");
    });
  });

  describe("workspace-files toggle", () => {
    it("is hidden for a session with no workspace", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: null }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      expect(screen.queryByTestId("share-workspace-files")).toBeNull();
    });

    it("turns sharing on for a workspace session that isn't sharing yet", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      const toggle = within(screen.getByTestId("share-workspace-files")).getByRole("switch");
      expect(toggle).toHaveAttribute("aria-checked", "false");

      fireEvent.click(toggle);
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
      );
    });

    it("turns sharing off when it is already on", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: true }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      const toggle = within(screen.getByTestId("share-workspace-files")).getByRole("switch");
      expect(toggle).toHaveAttribute("aria-checked", "true");

      fireEvent.click(toggle);
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: false }),
      );
    });
  });

  describe("sharing an automation", () => {
    const automationTarget = { kind: "automation", id: "st_1" };

    function renderAutomationDialog(overrides: Partial<SharedAutomation> = {}) {
      const automation: SharedAutomation = {
        id: "st_1",
        name: "Nightly triage",
        sessionMode: "new",
        ...overrides,
      };
      render(<PermissionsModal automation={automation} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ scheduled_task_sharing: true }),
      });
    }

    function grantee(userId: string, displayName = userId) {
      return { user_id: userId, scheduled_task_id: "st_1", level: 1, display_name: displayName };
    }

    it("lists grantees by name with Read as the only level", async () => {
      listAutomationMock.mockResolvedValue(
        grantList([grantee("alice@example.com", "Alice Example"), grantee("team-b")]),
      );

      renderAutomationDialog();

      expect(await screen.findByText("Alice Example")).toHaveAttribute(
        "title",
        "alice@example.com",
      );
      expect(screen.getByText("alice@example.com")).toBeInTheDocument();
      expect(screen.getByText("team-b")).toBeInTheDocument();
      expect(listAutomationMock).toHaveBeenCalledWith("st_1");
      expect(listMock).not.toHaveBeenCalled();
      // No level picker: both rows and the add form show a fixed Read.
      expect(screen.queryAllByRole("combobox")).toHaveLength(0);
      expect(screen.getAllByText("Read")).toHaveLength(3);
    });

    it("offers no public access, link or mobile sharing", async () => {
      listAutomationMock.mockResolvedValue(grantList([]));

      renderAutomationDialog();

      expect(await screen.findByText("No grants yet.")).toBeInTheDocument();
      expect(screen.getByRole("heading", { name: "Share this automation" })).toBeInTheDocument();
      expect(screen.queryByText("General access")).toBeNull();
      expect(screen.queryByRole("button", { name: /copy link/i })).toBeNull();
      expect(screen.queryByRole("button", { name: /open in mobile app/i })).toBeNull();
      expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
    });

    it("warns when an automation share went to an address nobody has used", async () => {
      listAutomationMock.mockResolvedValue(grantList([]));
      grantShareMock.mockResolvedValue({ ...grantee("carol.lee@example.com"), new_account: true });

      renderAutomationDialog();

      await screen.findByText("No grants yet.");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol.lee@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      const warning = await screen.findByTestId("share-unknown-grantee");
      expect(warning.textContent).toContain("carol.lee@example.com");
      expect(warning.textContent).toContain("this automation's runs");
    });

    it("adds and removes grantees through the automation's endpoints", async () => {
      listAutomationMock.mockResolvedValue(grantList([grantee("bob@example.com")]));
      grantShareMock.mockResolvedValue(grantee("carol@example.com"));
      revokeShareMock.mockResolvedValue(undefined);

      renderAutomationDialog();

      await screen.findByText("bob@example.com");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(automationTarget, "carol@example.com", 1),
      );

      const revokeButton = screen.getByRole("button", { name: /revoke/i });
      await waitFor(() => expect(revokeButton).toBeEnabled());
      fireEvent.click(revokeButton);
      await waitFor(() =>
        expect(revokeShareMock).toHaveBeenCalledWith(automationTarget, "bob@example.com"),
      );
      expect(grantMock).not.toHaveBeenCalled();
      expect(revokeMock).not.toHaveBeenCalled();
    });

    it.each([
      "An automation's owner cannot be granted access to it",
      "Sharing has been disabled for this Omnigent server",
    ])("shows the server's refusal: %s", async (message) => {
      listAutomationMock.mockResolvedValue(grantList([]));
      grantShareMock.mockRejectedValue(new Error(message));

      renderAutomationDialog();

      await screen.findByText("No grants yet.");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "owner@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      expect(await screen.findByText(message)).toBeInTheDocument();
    });

    it.each([
      ["new", false],
      ["continue", true],
    ] as const)(
      "explains how a %s-session automation's sessions are shared",
      async (sessionMode, replacesShares) => {
        listAutomationMock.mockResolvedValue(grantList([]));

        renderAutomationDialog({ sessionMode });

        expect(
          await screen.findByText(
            "Each run's session is shared with the people below, with Read access.",
          ),
        ).toBeInTheDocument();
        const replaced = screen.queryByText(/replaces the shares on the session it continues/);
        expect(replaced !== null).toBe(replacesShares);
        if (replaced) {
          expect(replaced).toHaveTextContent("people added there by hand, even at Edit or Manage");
          expect(replaced).toHaveTextContent("The owner and General access are kept.");
        }
      },
    );
  });

  describe("sharing a workflow", () => {
    const workflow = { id: "a".repeat(32), name: "Release" };
    const workflowTarget = { kind: "workflow", id: workflow.id };

    function grantee(userId: string, displayName = userId) {
      return { user_id: userId, workflow_id: workflow.id, level: 1, display_name: displayName };
    }

    it("shares it at Read through the workflow's endpoints, with no public access or link", async () => {
      listWorkflowMock.mockResolvedValue(grantList([grantee("bob@example.com", "Bob")]));
      grantShareMock.mockResolvedValue(grantee("carol@example.com"));
      revokeShareMock.mockResolvedValue(undefined);

      render(<PermissionsModal workflow={workflow} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ workflow_sharing: true }),
      });

      expect(await screen.findByText("Bob")).toHaveAttribute("title", "bob@example.com");
      expect(screen.getByRole("heading", { name: "Share this workflow" })).toBeInTheDocument();
      expect(
        screen.getByText(
          "The people below can view this workflow, run it and make a copy. Their runs stay private.",
        ),
      ).toBeInTheDocument();
      expect(listWorkflowMock).toHaveBeenCalledWith(workflow.id);
      expect(listMock).not.toHaveBeenCalled();
      expect(screen.queryAllByRole("combobox")).toHaveLength(0);
      expect(screen.getAllByText("Read")).toHaveLength(2);
      expect(screen.queryByText("General access")).toBeNull();
      expect(screen.queryByRole("button", { name: /copy link/i })).toBeNull();

      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(workflowTarget, "carol@example.com", 1),
      );
      const revokeButton = screen.getByRole("button", { name: /revoke/i });
      await waitFor(() => expect(revokeButton).toBeEnabled());
      fireEvent.click(revokeButton);
      await waitFor(() =>
        expect(revokeShareMock).toHaveBeenCalledWith(workflowTarget, "bob@example.com"),
      );
      expect(grantMock).not.toHaveBeenCalled();
    });
  });

  describe("sharing a space", () => {
    const space = { id: "space-1", name: "Launch board" };
    const spaceTarget = { kind: "space", id: space.id };

    function grantee(userId: string, level: number, displayName = userId) {
      return { user_id: userId, space_id: space.id, level, display_name: displayName };
    }

    async function chooseLevel(trigger: HTMLElement, name: string) {
      await waitFor(() => expect(trigger).toBeEnabled());
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      fireEvent.click(await screen.findByRole("option", { name }));
    }

    it("shares it at Can view, Can edit or Can manage, with no public access or link", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 2, "Bob")]));
      grantShareMock.mockResolvedValue(grantee("carol@example.com", 3));
      revokeShareMock.mockResolvedValue(undefined);

      render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ features: { spaces: true } }),
      });

      expect(await screen.findByText("Bob")).toHaveAttribute("title", "bob@example.com");
      expect(screen.getByRole("heading", { name: "Share this space" })).toBeInTheDocument();
      expect(listSpaceMock).toHaveBeenCalledWith(space.id);
      expect(listMock).not.toHaveBeenCalled();
      expect(screen.queryByText("General access")).toBeNull();
      // Its link opens the space for the people it is shared with; there is no session link.
      expect(screen.getByRole("button", { name: "Copy link" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Open in mobile app" })).toBeNull();
      expect(
        screen.getByRole("combobox", { name: "Permission level for bob@example.com" }),
      ).toHaveTextContent("Can edit");

      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol@example.com" },
      });
      await chooseLevel(
        screen.getByRole("combobox", { name: "New user permission" }),
        "Can manage",
      );
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, "carol@example.com", 3, true),
      );

      await chooseLevel(
        screen.getByRole("combobox", { name: "Permission level for bob@example.com" }),
        "Can view",
      );
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, "bob@example.com", 1),
      );
      fireEvent.click(screen.getByRole("button", { name: "Revoke access for Bob" }));
      await waitFor(() =>
        expect(revokeShareMock).toHaveBeenCalledWith(spaceTarget, "bob@example.com"),
      );
      expect(grantMock).not.toHaveBeenCalled();
    });

    const TEMPLATES = {
      features: { spaces: true },
      space_templates: true,
      space_template_links: true,
    };

    it("in template mode grants only template use and offers the template link", async () => {
      const template = { ...space, share_mode: "template" as const, template_id: "tpl-1" };
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 0, "Bob")]));
      grantShareMock.mockResolvedValue(grantee("carol@example.com", 0));

      render(<PermissionsModal space={template} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper(TEMPLATES),
      });

      expect(await screen.findByText("Bob")).toBeInTheDocument();
      // The only level there, so it's shown, not chosen.
      expect(
        screen.queryByRole("combobox", { name: "Permission level for bob@example.com" }),
      ).toBeNull();
      expect(screen.getAllByText("Can use as template").length).toBeGreaterThan(0);
      expect(screen.getByRole("button", { name: "Copy template link" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Copy link" })).toBeNull();
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, "carol@example.com", 0, true),
      );
      // A second grant in the same dialog is template use too.
      grantShareMock.mockResolvedValue(grantee("dan@example.com", 0));
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "dan@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: /grant/i }));
      await waitFor(() =>
        expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, "dan@example.com", 0, true),
      );
    });

    it.each(["read_only", "restricted_read_only"] as const)(
      "offers template mode where sharing is %s",
      async (mode) => {
        listSpaceMock.mockResolvedValue(grantList([]));
        render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ ...TEMPLATES, sharing_mode: mode }),
        });
        expect(
          await screen.findByRole("heading", { name: "Share this space" }),
        ).toBeInTheDocument();
        expect(screen.getByRole("radiogroup", { name: "Share as" })).toBeInTheDocument();
      },
    );

    it.each(["read_only", "restricted_read_only"] as const)(
      "grants template use on a template where sharing is %s",
      async (mode) => {
        const template = { ...space, share_mode: "template" as const, template_id: "tpl-1" };
        listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 0, "Bob")]));
        grantShareMock.mockResolvedValue(grantee("dan@example.com", 0));
        const { container } = render(
          <PermissionsModal space={template} open onOpenChange={() => {}} />,
          { wrapper: createInfoWrapper({ ...TEMPLATES, sharing_mode: mode }) },
        );
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.assign(navigator, { clipboard: { writeText } });
        expect(await screen.findByText("Bob")).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Copy template link" }));
        await waitFor(() =>
          expect(writeText).toHaveBeenCalledWith(
            expect.stringMatching(/\/space\/template\/tpl-1$/),
          ),
        );
        fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
          target: { value: "dan@example.com" },
        });
        fireEvent.click(screen.getByRole("button", { name: /grant/i }));
        await waitFor(() =>
          expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, "dan@example.com", 0, true),
        );
        // The grant completed: the field clears, and no error is shown.
        await waitFor(() =>
          expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""),
        );
        expect(container.querySelector("p.text-destructive")).toBeNull();
      },
    );

    it("offers the mode and template link where grants aren't kept here", async () => {
      listSpaceMock.mockClear();
      const template = { ...space, share_mode: "template" as const, template_id: "tpl-1" };
      render(<PermissionsModal space={template} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ ...TEMPLATES, space_sharing: false }),
      });
      expect(await screen.findByRole("radio", { name: "Template" })).toBeChecked();
      expect(screen.getByRole("button", { name: "Copy template link" })).toBeInTheDocument();
      expect(screen.queryByPlaceholderText("alice@example.com")).toBeNull();
      expect(listSpaceMock).not.toHaveBeenCalled();
    });

    it("switches how a space is shared with the Space and Template buttons", async () => {
      listSpaceMock.mockResolvedValue(grantList([]));
      const switchMode = vi.mocked(setSpaceShareMode);
      switchMode.mockResolvedValue({
        ...space,
        share_mode: "template",
        template_id: "tpl-1",
      } as Awaited<ReturnType<typeof setSpaceShareMode>>);
      render(
        <PermissionsModal space={{ ...space, share_mode: "space" }} open onOpenChange={() => {}} />,
        { wrapper: createInfoWrapper(TEMPLATES) },
      );

      const spaceButton = await screen.findByRole("radio", { name: "Space" });
      expect(spaceButton).toBeChecked();
      fireEvent.click(spaceButton);
      expect(switchMode).not.toHaveBeenCalled();

      fireEvent.keyDown(spaceButton, { key: "ArrowRight" });
      await waitFor(() => expect(switchMode).toHaveBeenCalledWith(space.id, "template"));
      await waitFor(() => expect(screen.getByRole("radio", { name: "Template" })).toBeChecked());
      expect(screen.getByRole("radio", { name: "Template" })).toHaveFocus();
    });

    it("keeps the mode and explains why when a shared space can't switch", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 1, "Bob")]));
      vi.mocked(setSpaceShareMode).mockRejectedValue(
        new Error("Remove everyone it's shared with first"),
      );
      render(
        <PermissionsModal space={{ ...space, share_mode: "space" }} open onOpenChange={() => {}} />,
        { wrapper: createInfoWrapper(TEMPLATES) },
      );

      fireEvent.click(await screen.findByRole("radio", { name: "Template" }));
      expect(
        await screen.findByText(
          "Remove everyone it’s shared with before changing how it’s shared.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Space" })).toBeChecked();
    });

    it("in space mode offers view, edit and manage, not template use", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 1, "Bob")]));
      render(
        <PermissionsModal space={{ ...space, share_mode: "space" }} open onOpenChange={() => {}} />,
        {
          wrapper: createInfoWrapper(TEMPLATES),
        },
      );

      expect(await screen.findByRole("radio", { name: "Space" })).toBeChecked();
      expect(screen.getByRole("radio", { name: "Template" })).not.toBeChecked();
      const trigger = await screen.findByRole("combobox", { name: "New user permission" });
      await waitFor(() => expect(trigger).toBeEnabled());
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      expect(await screen.findByRole("option", { name: "Can manage" })).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: "Can use as template" })).toBeNull();
    });

    it("doesn't offer template sharing on a server that doesn't say it supports it", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 1, "Bob")]));
      render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ features: { spaces: true } }),
      });

      const trigger = await screen.findByRole("combobox", { name: "New user permission" });
      await waitFor(() => expect(trigger).toBeEnabled());
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      expect(await screen.findByRole("option", { name: "Can view" })).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: "Can use as template" })).toBeNull();
    });

    it("names the owner and asks before a manager gives up their own access", async () => {
      const managed = { ...space, owner_id: "alice@example.com", viewer_id: "bob@example.com" };
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 3, "Bob")]));
      revokeShareMock.mockResolvedValue(undefined);
      const onOpenChange = vi.fn();
      render(<PermissionsModal space={managed} open onOpenChange={onOpenChange} />, {
        wrapper: createInfoWrapper({ features: { spaces: true } }),
      });

      expect(await screen.findByText("alice@example.com")).toBeInTheDocument();
      expect(screen.getByText("Owner")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Revoke access for alice@example.com" }),
      ).toBeNull();
      // The full level fits its column.
      expect(
        screen.getByRole("combobox", { name: "Permission level for bob@example.com" }),
      ).toHaveClass("w-32");

      fireEvent.click(screen.getByRole("button", { name: "Revoke access for Bob" }));
      expect(revokeShareMock).not.toHaveBeenCalled();
      const confirm = screen.getByRole("alertdialog", { name: "Change your own access" });
      fireEvent.click(within(confirm).getByRole("button", { name: "Remove my access" }));
      await waitFor(() =>
        expect(revokeShareMock).toHaveBeenCalledWith(spaceTarget, "bob@example.com"),
      );
      await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    });

    it.each(["bob@example.com"])(
      "warns instead of lowering a grant from the add form (%s)",
      async (typed) => {
        listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 3, "Bob")]));
        render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ features: { spaces: true } }),
        });
        await screen.findByText("Bob");
        fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
          target: { value: typed },
        });
        fireEvent.click(screen.getByRole("button", { name: /grant/i }));
        expect(
          await screen.findByText("Bob already has Can manage. Change it in the list above."),
        ).toBeInTheDocument();
        expect(grantShareMock).not.toHaveBeenCalled();
      },
    );

    it.each([
      ["while the list is still loading", "bob@example.com", "pending"],
      ["over a stale list that lacks the grant", "bob@example.com", "stale"],
      ["for the viewer themselves", "me@example.com", "self"],
    ] as const)(
      "adds without lowering access the server already holds, %s",
      async (_case, typed, state) => {
        const own = { ...space, owner_id: "alice@example.com", viewer_id: "me@example.com" };
        if (state === "pending") listSpaceMock.mockReturnValue(new Promise(() => {}));
        else listSpaceMock.mockResolvedValue(grantList([]));
        grantShareMock.mockResolvedValue(
          grantee(typed, 3, typed === "me@example.com" ? "You" : "Bob"),
        );
        render(<PermissionsModal space={own} open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ features: { spaces: true } }),
        });
        const box = await screen.findByPlaceholderText("alice@example.com");
        fireEvent.change(box, { target: { value: typed } });
        fireEvent.click(screen.getByRole("button", { name: /grant/i }));
        // Can view is the default; the server keeps the Can manage it already holds.
        await waitFor(() =>
          expect(grantShareMock).toHaveBeenCalledWith(spaceTarget, typed, 1, true),
        );
        expect(
          await screen.findByText(/already has Can manage\. Change it in the list above\./),
        ).toBeInTheDocument();
      },
    );

    it("still lists and removes grants while sharing is off", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 2, "Bob")]));
      revokeShareMock.mockResolvedValue(undefined);
      render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ features: { spaces: true }, sharing_mode: "off" }),
      });
      expect(await screen.findByText("Bob")).toBeInTheDocument();
      expect(screen.queryByPlaceholderText("alice@example.com")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Revoke access for Bob" }));
      await waitFor(() =>
        expect(revokeShareMock).toHaveBeenCalledWith(spaceTarget, "bob@example.com"),
      );
    });

    it("offers only Can view where the server allows read-only sharing", async () => {
      listSpaceMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ features: { spaces: true }, sharing_mode: "read_only" }),
      });
      const trigger = await screen.findByRole("combobox", { name: "New user permission" });
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      expect(await screen.findByRole("option", { name: "Can view" })).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: "Can edit" })).toBeNull();
      expect(screen.queryByRole("option", { name: "Can manage" })).toBeNull();
    });
  });

  describe("a grants list that fails to load", () => {
    it.each([
      ["an automation", () => listAutomationMock],
      ["a session", () => listMock],
    ] as const)("shows the error for %s instead of an empty list", async (kind, mock) => {
      mock().mockRejectedValue(new Error("Agents cannot view who this is shared with"));

      render(
        kind === "a session" ? (
          <PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />
        ) : (
          <PermissionsModal
            automation={{ id: "st_1", name: "Nightly triage", sessionMode: "new" }}
            open
            onOpenChange={() => {}}
          />
        ),
        { wrapper: createInfoWrapper({}) },
      );

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't load who has access: Agents cannot view who this is shared with",
      );
      expect(screen.queryByText("No grants yet.")).toBeNull();
    });
  });

  describe("a session an automation manages", () => {
    const managed = { id: "st_1", name: "Nightly triage" };
    const bob = { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 };

    function sessionDialog(open: boolean, onOpenChange: (open: boolean) => void = () => {}) {
      return (
        <MemoryRouter>
          <PermissionsModal sessionId="conv_abc" open={open} onOpenChange={onOpenChange} />
        </MemoryRouter>
      );
    }

    it("warns with the grants from one request and links to the automation's share dialog", async () => {
      listMock.mockResolvedValue(grantList([bob], managed));
      const onOpenChange = vi.fn();

      // No automation-sharing capability: runs replace the shares regardless.
      render(sessionDialog(true, onOpenChange), {
        wrapper: createInfoWrapper({ features: { automations_v2: true } }),
      });

      await screen.findByText("bob@example.com");
      const notice = screen.getByTestId("share-managed-by-automation");
      expect(listMock).toHaveBeenCalledTimes(1);
      expect(notice).toHaveTextContent("Sharing is managed by an automation");
      expect(notice).toHaveTextContent(
        "Shares added or removed here are replaced with the automation's list on each run of " +
          "“Nightly triage” and whenever its sharing changes. General access isn't affected.",
      );
      // A warning only: the grants stay editable.
      expect(screen.getByRole("button", { name: /grant/i })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /revoke/i })).toBeEnabled();

      const link = within(notice).getByRole("link", { name: "Nightly triage" });
      expect(link).toHaveAttribute("href", "/tasks/st_1?share=1");
      fireEvent.click(link);
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });

    it("links to the automations list on a server without automation pages", async () => {
      listMock.mockResolvedValue(grantList([], managed));

      render(sessionDialog(true), { wrapper: createInfoWrapper({}) });

      const notice = await screen.findByTestId("share-managed-by-automation");
      expect(within(notice).getByRole("link", { name: "Nightly triage" })).toHaveAttribute(
        "href",
        "/tasks",
      );
    });

    it("keeps the warning from the loaded list while closed and reopening", async () => {
      listMock.mockResolvedValueOnce(grantList([bob], managed));
      const view = render(sessionDialog(true), { wrapper: createInfoWrapper({}) });
      await screen.findByTestId("share-managed-by-automation");

      view.rerender(sessionDialog(false));
      // The reopened dialog refetches; until then it shows the list it loaded.
      listMock.mockReturnValue(new Promise(() => {}));
      view.rerender(sessionDialog(true));

      expect(await screen.findByTestId("share-managed-by-automation")).toBeInTheDocument();
      expect(screen.getByText("bob@example.com")).toBeInTheDocument();
      await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2));
    });

    it("shows no warning when no automation manages the session", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(sessionDialog(true), { wrapper: createInfoWrapper({}) });

      await screen.findByText("No grants yet.");
      expect(screen.queryByTestId("share-managed-by-automation")).toBeNull();
    });
  });
});
