import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { computeAccessibleName } from "dom-accessibility-api";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { ServerInfo, SharingMode } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
import { AddUserField, PermissionsModal, type SharedAutomation } from "./PermissionsModal";
import type * as SessionsApiModule from "@/lib/sessionsApi";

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
/** A project catalog in which the session's project gives its sessions' access by its Share. */
function factoryProjectClient(): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(
    ["projects"],
    [{ id: "project", name: "Work", sessions_follow_project_acl: true }],
  );
  return client;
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
    comment_sharing_enabled: false,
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

/** A listbox's or native select's option names: a role option's name leaves out its description. */
function optionNames(listbox: HTMLElement): string[] {
  return within(listbox)
    .getAllByRole("option")
    .map((option) => computeAccessibleName(option));
}

/** Picks a role by name in a session's native role select. */
function pickRole(select: HTMLElement, name: string) {
  const option = within(select).getByRole<HTMLOptionElement>("option", { name });
  // A change event still reaches React's handler on a disabled select, so check it can be used.
  expect(select).toBeEnabled();
  fireEvent.change(select, { target: { value: option.value } });
}

/** The box a native role select sits in with its chevron; it carries the select's width. */
function levelBox(name: string): HTMLElement {
  const box = screen.getByRole("combobox", { name }).parentElement;
  if (!box) throw new Error(`${name} has no box`);
  return box;
}

/** Flips the General access switch once the loaded grants show it in the other state. */
async function setGeneralAccess(on: boolean) {
  const toggle = await screen.findByRole("switch", { name: "General access" });
  await waitFor(() => {
    expect(toggle).toBeEnabled();
    expect(toggle).toHaveAttribute("aria-checked", String(!on));
  });
  fireEvent.click(toggle);
}

beforeEach(() => {
  listMock.mockReset();
  grantMock.mockReset();
  revokeMock.mockReset();
  listAutomationMock.mockReset();
  grantShareMock.mockReset();
  revokeShareMock.mockReset();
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
  // A session's own role pickers are native selects, so only the General access role
  // menu opens a popper to anchor.
  it("anchors the General access role menu below the start of its trigger", async () => {
    listMock.mockResolvedValue(
      grantList([
        { user_id: "bob@example.com", conversation_id: "conv_abc", level: 2 },
        { user_id: "__public__", conversation_id: "conv_abc", level: 1 },
      ]),
    );

    render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
      wrapper: createInfoWrapper({ public_sharing_max_level: "edit" }),
    });

    const trigger = await screen.findByRole("combobox", { name: "General access role" });
    await waitFor(() => expect(trigger).toBeEnabled());
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });

    const menu = await screen.findByRole("listbox");
    await waitFor(() => {
      expect(menu).toHaveAttribute("data-side", "bottom");
      expect(menu).toHaveAttribute("data-align", "start");
    });
    expect(within(menu).getByRole("option", { name: "Viewer" })).toBeInTheDocument();

    fireEvent.keyDown(menu, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).not.toBeInTheDocument());
    await waitFor(() => expect(trigger).toHaveFocus());
  });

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

    const grantBtn = screen.getByRole("button", { name: /invite/i });
    fireEvent.click(grantBtn);

    await waitFor(() => {
      expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol@example.com", 1);
    });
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

      pickRole(
        screen.getByRole("combobox", { name: "Permission level for bob@example.com" }),
        "Editor",
      );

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
    expect(screen.getAllByRole("combobox")).toHaveLength(2); // bob + grant form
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
    fireEvent.click(screen.getByRole("button", { name: /invite/i }));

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
    expect(screen.getByText("Manager")).toBeInTheDocument();

    for (const trigger of triggers) {
      // The full option list is exactly Viewer and Editor. A "Manager" entry here
      // means the UI re-exposed grantable manage; any other extra entry means
      // a new level was added without deciding whether it's grantable.
      expect(optionNames(trigger)).toEqual(["Viewer", "Editor"]);
    }
  });

  /** Each grant-level dropdown's role names. */
  function levelOptionsPerDropdown(): string[][] {
    // Grant-level dropdowns only; "General access role" is the public-link select.
    return screen
      .getAllByRole("combobox")
      .filter((trigger) => trigger.getAttribute("aria-label") !== "General access role")
      .map((select) => optionNames(select));
  }

  describe("comment level", () => {
    it("offers Commenter between Viewer and Editor in every dropdown when the server enables it", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: true }),
      });
      await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());
      // bob's row + the add-grant form.
      expect(levelOptionsPerDropdown()).toEqual([
        ["Viewer", "Commenter", "Editor"],
        ["Viewer", "Commenter", "Editor"],
      ]);
    });

    it("grants level 5 when Commenter is picked in the add form", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({
        user_id: "carol@example.com",
        conversation_id: "conv_abc",
        level: 5,
      });
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: true }),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      fireEvent.change(screen.getByLabelText("User ID"), {
        target: { value: "carol@example.com" },
      });
      pickRole(screen.getByRole("combobox", { name: "New user permission" }), "Commenter");
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await waitFor(() =>
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol@example.com", 5),
      );
    });

    it("hides Commenter when the server leaves comment sharing off", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: false }),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(levelOptionsPerDropdown()).toEqual([["Viewer", "Editor"]]);
    });

    it("still renders an existing comment grant after the server turns comment sharing off", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "dana@example.com", conversation_id: "conv_abc", level: 5 }]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: false }),
      });
      await waitFor(() => expect(screen.getByText("dana@example.com")).toBeInTheDocument());
      expect(
        screen.getByRole("combobox", { name: "Permission level for dana@example.com" }),
      ).toHaveDisplayValue("Commenter");
    });

    // "Commenter" is longer than Viewer and Editor; a session's usual widths clip it.
    it("widens every level select to fit Commenter when the server enables it", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: true }),
      });
      await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());
      expect(levelBox("Permission level for bob@example.com")).toHaveClass("w-32");
      expect(levelBox("New user permission")).toHaveClass("w-32");
    });

    it("keeps a session's usual level widths when no comment level can show", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 }]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: false }),
      });
      await waitFor(() => expect(screen.getByText("bob@example.com")).toBeInTheDocument());
      const row = levelBox("Permission level for bob@example.com");
      expect(row).toHaveClass("w-28");
      expect(row).not.toHaveClass("w-32");
      const add = levelBox("New user permission");
      expect(add).toHaveClass("w-24");
      expect(add).not.toHaveClass("w-32");
    });

    it("widens every row for an existing comment grant after the server turns comment sharing off", async () => {
      listMock.mockResolvedValue(
        grantList([
          { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 },
          { user_id: "dana@example.com", conversation_id: "conv_abc", level: 5 },
        ]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ comment_sharing_enabled: false }),
      });
      await waitFor(() => expect(screen.getByText("dana@example.com")).toBeInTheDocument());
      // Both rows widen together, so the level column stays aligned.
      for (const user of ["bob@example.com", "dana@example.com"]) {
        expect(levelBox(`Permission level for ${user}`)).toHaveClass("w-32");
      }
      // The add form can't offer Commenter here, so it keeps its usual width.
      expect(levelBox("New user permission")).toHaveClass("w-24");
    });

    it("puts a picked Commenter back to Viewer when the server turns comment sharing off", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({
        user_id: "carol@example.com",
        conversation_id: "conv_abc",
        level: 1,
      });
      const qc = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const modal = (commentSharing: boolean) => (
        <QueryClientProvider client={qc}>
          <TooltipProvider>
            <CapabilitiesProvider info={serverInfo({ comment_sharing_enabled: commentSharing })}>
              <PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />
            </CapabilitiesProvider>
          </TooltipProvider>
        </QueryClientProvider>
      );
      const { rerender } = render(modal(true));
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      const select = screen.getByRole("combobox", { name: "New user permission" });
      pickRole(select, "Commenter");
      expect(select).toHaveDisplayValue("Commenter");

      rerender(modal(false));
      expect(select).toHaveDisplayValue("Viewer");
      fireEvent.change(screen.getByLabelText("User ID"), {
        target: { value: "carol@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await waitFor(() =>
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol@example.com", 1),
      );
    });

    it("puts a picked Editor back to Viewer when the server turns read-only sharing on", async () => {
      listMock.mockResolvedValue(grantList([]));
      grantMock.mockResolvedValue({
        user_id: "carol@example.com",
        conversation_id: "conv_abc",
        level: 1,
      });
      const qc = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const modal = (mode: SharingMode) => (
        <QueryClientProvider client={qc}>
          <TooltipProvider>
            <CapabilitiesProvider info={serverInfo({ sharing_mode: mode })}>
              <PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />
            </CapabilitiesProvider>
          </TooltipProvider>
        </QueryClientProvider>
      );
      const { rerender } = render(modal("on"));
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      const select = screen.getByRole("combobox", { name: "New user permission" });
      pickRole(select, "Editor");
      expect(select).toHaveDisplayValue("Editor");

      // The picker leaves Editor out now, so the grant it sends must not ask for Edit.
      rerender(modal("read_only"));
      expect(select).toHaveDisplayValue("Viewer");
      fireEvent.change(screen.getByLabelText("User ID"), {
        target: { value: "carol@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await waitFor(() =>
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "carol@example.com", 1),
      );
    });

    it("offers Viewer and Commenter (not Editor) under read-only sharing", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ sharing_mode: "read_only", comment_sharing_enabled: true }),
      });
      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(
        screen.getByText(
          "This server allows read-only sharing, so people can only be added as Viewers or Commenters.",
        ),
      ).toBeInTheDocument();
      expect(levelOptionsPerDropdown()).toEqual([["Viewer", "Commenter"]]);
    });

    it("shows an existing comment grant as a fixed Commenter label under read-only sharing", async () => {
      listMock.mockResolvedValue(
        grantList([{ user_id: "dana@example.com", conversation_id: "conv_abc", level: 5 }]),
      );
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ sharing_mode: "read_only", comment_sharing_enabled: true }),
      });
      await waitFor(() => expect(screen.getByText("dana@example.com")).toBeInTheDocument());
      // Read-only sharing renders existing grants as fixed labels, not selects.
      const row = screen.getByTitle("dana@example.com").parentElement!;
      expect(within(row).getByText("Commenter")).toBeInTheDocument();
      expect(within(row).queryByRole("combobox")).not.toBeInTheDocument();
    });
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

    it.each(["al", "alice@example.com"])(
      "shows suggestions and preserves free-form Enter for %s",
      async (value) => {
        // Guards the core field's native form submission when a host also suggests the typed ID.
        function ShareForm() {
          const [typed, setTyped] = useState("");
          const [submitted, setSubmitted] = useState("");
          const [submissions, setSubmissions] = useState(0);
          return (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                setSubmitted(typed);
                setSubmissions((count) => count + 1);
              }}
            >
              <AddUserField value={typed} onChange={setTyped} />
              <button type="submit">Grant</button>
              <output aria-label="Submitted user">{submitted}</output>
              <output aria-label="Submission count">{submissions}</output>
            </form>
          );
        }
        render(<ShareForm />, { wrapper: createWrapper() });
        const input = screen.getByRole("combobox");
        await userEvent.click(input);
        fireEvent.change(input, { target: { value } });
        await userEvent.keyboard("{Enter}");
        expect(screen.getByRole("status", { name: "Submitted user" })).toHaveTextContent(value);
        expect(screen.getByRole("status", { name: "Submission count" })).toHaveTextContent("1");
        await screen.findByRole("listbox");
        expect(screen.getByRole("option", { name: /Alice/ })).toBeVisible();
        expect(screen.getByRole("option", { name: /Amir/ })).toBeVisible();
        await userEvent.keyboard("{Enter}");
        expect(screen.getByRole("status", { name: "Submitted user" })).toHaveTextContent(value);
        expect(screen.getByRole("status", { name: "Submission count" })).toHaveTextContent("2");
        expect(input).toHaveValue(value);
      },
    );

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
      expect(screen.queryByRole("button", { name: /invite/i })).not.toBeInTheDocument();
      expect(screen.queryByRole("switch")).not.toBeInTheDocument();
    });

    it("on: renders the full controls with no disabled/read-only notice", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("on"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(screen.getByRole("button", { name: /invite/i })).toBeInTheDocument();
      expect(
        screen.getByText("Choose who can see this session and what they can do."),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Please be careful when sharing/)).not.toBeInTheDocument();
      expect(
        screen.queryByText("Sharing has been disabled for this Omnigent server."),
      ).not.toBeInTheDocument();
    });

    it("read_only: shows the read-only notice, keeps Invite, offers only Viewer", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("read_only"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(
        screen.getByText(
          "This server allows read-only sharing, so people can only be added as Viewers.",
        ),
      ).toBeInTheDocument();
      // Viewer grants are still allowed, so the Invite control stays.
      expect(screen.getByRole("button", { name: /invite/i })).toBeInTheDocument();
      // The add-form role select must offer only Viewer (Editor is hidden).
      expect(optionNames(screen.getByRole("combobox", { name: "New user permission" }))).toEqual([
        "Viewer",
      ]);
    });

    it("restricted_read_only: presents the same read-only UI when the workspace is unknown", async () => {
      listMock.mockResolvedValue(grantList([]));

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createSharingWrapper("restricted_read_only"),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalledWith("conv_abc"));
      expect(
        screen.getByText(
          "This server allows read-only sharing, so people can only be added as Viewers.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /invite/i })).toBeInTheDocument();
      expect(optionNames(screen.getByRole("combobox", { name: "New user permission" }))).toEqual([
        "Viewer",
      ]);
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
      fireEvent.click(screen.getByRole("button", { name: /invite/i }));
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
        const grantButton = screen.getByRole("button", { name: /invite/i });
        expect(screen.getByLabelText("User ID")).toBeDisabled();
        expect(screen.getByRole("combobox", { name: "New user permission" })).toBeDisabled();
        expect(grantButton).toHaveAccessibleDescription(warning.textContent ?? "");
        // A user id in the field must not re-enable Grant: submitting would be
        // a silent no-op because handleGrant bails out for blocked workspaces.
        fireEvent.change(screen.getByLabelText("User ID"), { target: { value: "bob" } });
        expect(grantButton).toBeDisabled();
        fireEvent.click(grantButton);
        expect(screen.getByRole("switch", { name: "General access" })).toBeDisabled();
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
      expect(screen.getByRole("button", { name: /invite/i })).toBeEnabled();

      rerender(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice"
          open
          onOpenChange={() => {}}
        />,
      );
      const grantButton = screen.getByRole("button", { name: /invite/i });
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
        fireEvent.click(screen.getByRole("button", { name: /invite/i }));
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
        await setGeneralAccess(false);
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
      expect(screen.getByRole("button", { name: /invite/i })).toBeInTheDocument();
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
      expect(screen.getByRole("switch", { name: "General access" })).toBeInTheDocument();
    });

    const publicViewer = { user_id: "__public__", conversation_id: "conv_abc", level: 1 };

    it.each([
      ["Viewer", "read", false],
      ["Editor", "edit", true],
    ] as const)(
      "turns on as Viewer and back off under a %s ceiling, leaving people's roles alone",
      async (_ceiling, maxLevel, offersRole) => {
        const people = [
          { user_id: "bob@example.com", conversation_id: "conv_abc", level: 2 },
          { user_id: "mia@example.com", conversation_id: "conv_abc", level: 3 },
        ];
        // Each change refetches the list, so it answers with the grants the change made.
        listMock.mockResolvedValue(grantList(people));
        grantMock.mockImplementation(async () => {
          listMock.mockResolvedValue(grantList([...people, publicViewer]));
          return publicViewer;
        });
        revokeMock.mockImplementation(async () => {
          listMock.mockResolvedValue(grantList(people));
        });
        render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ public_sharing_max_level: maxLevel }),
        });
        const toggle = await screen.findByRole("switch", { name: "General access" });
        // While it's off there is nothing to pick a role for.
        expect(screen.queryByRole("combobox", { name: "General access role" })).toBeNull();

        await setGeneralAccess(true);
        await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
        expect(grantMock).toHaveBeenCalledExactlyOnceWith("conv_abc", "__public__", 1);
        if (offersRole) {
          expect(
            await screen.findByRole("combobox", { name: "General access role" }),
          ).toHaveTextContent(/^Viewer$/);
        } else {
          expect(screen.queryByRole("combobox", { name: "General access role" })).toBeNull();
        }

        await setGeneralAccess(false);
        await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"));
        expect(revokeMock).toHaveBeenCalledExactlyOnceWith("conv_abc", "__public__");
        expect(screen.queryByRole("combobox", { name: "General access role" })).toBeNull();
        // Only the public grant changed: Bob is still an Editor and Mia still a Manager.
        expect(grantMock).toHaveBeenCalledTimes(1);
        expect(
          screen.getByRole("combobox", { name: "Permission level for bob@example.com" }),
        ).toHaveDisplayValue("Editor");
        expect(screen.getByText("Manager")).toBeInTheDocument();
      },
    );

    it("grants public Edit only when the server explicitly permits it", async () => {
      listMock.mockResolvedValue(grantList([publicViewer]));
      grantMock.mockResolvedValue({ ...publicViewer, level: 2 });
      render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_max_level: "edit" }),
      });
      const role = await screen.findByRole("combobox", { name: "General access role" });
      await waitFor(() => expect(role).toBeEnabled());
      role.focus();
      fireEvent.keyDown(role, { key: "Enter" });
      const listbox = await screen.findByRole("listbox");
      expect(optionNames(listbox)).toEqual(["Viewer", "Editor"]);
      fireEvent.click(within(listbox).getByRole("option", { name: "Editor" }));
      await waitFor(() => expect(grantMock).toHaveBeenCalledWith("conv_abc", "__public__", 2));
    });

    it("shows a stored public Comment grant as Viewer under an Edit ceiling", async () => {
      // Comment is stored as 5, above Edit's 2, so a clamp by value would show Editor.
      listMock.mockResolvedValue(grantList([{ ...publicViewer, level: 5 }]));
      render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ public_sharing_max_level: "edit" }),
      });
      expect(
        await screen.findByRole("combobox", { name: "General access role" }),
      ).toHaveTextContent(/^Viewer$/);
    });

    it.each([undefined, "read"] as const)(
      "offers no role menu for a %s ceiling, only the switch",
      async (level) => {
        listMock.mockResolvedValue(grantList([publicViewer]));
        render(<PermissionsModal sessionId="conv_abc" open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ public_sharing_max_level: level }),
        });
        const toggle = await screen.findByRole("switch", { name: "General access" });
        await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
        expect(screen.queryByRole("combobox", { name: "General access role" })).toBeNull();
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
      await setGeneralAccess(false);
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
        "including anyone with general access, can see all files in its folder, not just this one. Sharing this file turns that on.",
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
        fireEvent.click(screen.getByRole("button", { name: "Invite" }));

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
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));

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
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));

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
              await screen.findByText(/Could not copy the link\. Every Viewer can now see/),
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
        await setGeneralAccess(true);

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

        expect(screen.getByRole("button", { name: "Invite" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Copy file link" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Open in mobile app" })).toBeDisabled();
        expect(screen.getByRole("combobox", { name: "Permission level for bob" })).toBeDisabled();
        if (sessionError) expect(screen.getByText(sessionError.message)).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Revoke access for bob" }));
        await waitFor(() => expect(revokeMock).toHaveBeenCalledWith("conv_abc", "bob"));
        await setGeneralAccess(false);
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
        within(screen.getByRole("note")).getByText("Shares the entire session and all its files"),
      ).toBeInTheDocument();
      expect(screen.getByRole("note")).toHaveTextContent(
        "Every Viewer of this session, including anyone with general access, can see all files in its folder, not just this one. Includes all messages. New invites default to Viewer; existing roles stay.",
      );
      expect(screen.getByRole("button", { name: "Copy file link" })).toBeEnabled();
      expect(
        within(screen.getByTestId("share-workspace-files")).getByText("artifacts/report.html"),
      ).toBeInTheDocument();
      await waitFor(() => expect(screen.getByText("No grants yet.")).toBeInTheDocument());
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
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
        fireEvent.click(screen.getByRole("button", { name: "Invite" }));
        await waitFor(() =>
          expect(screen.getByPlaceholderText("alice@example.com")).toHaveValue(""),
        );
        expect(grantMock).not.toHaveBeenCalled();
        expect(revokeMock).not.toHaveBeenCalled();
      },
    );

    it("raises an existing Commenter to Editor when the file is shared at Editor", async () => {
      // Comment is stored as 5 but ranks below Edit (2), so the Comment grant doesn't cover it.
      const dana = { user_id: "dana@example.com", conversation_id: "conv_abc", level: 5 };
      listMock.mockResolvedValue(grantList([dana]));
      grantMock.mockResolvedValue({ ...dana, level: 2 });
      render(
        <PermissionsModal sessionId="conv_abc" filePath="report.md" open onOpenChange={() => {}} />,
        { wrapper: createWrapper() },
      );
      await screen.findByText("dana@example.com");
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "dana@example.com" },
      });
      pickRole(screen.getByRole("combobox", { name: "New user permission" }), "Editor");
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      await waitFor(() =>
        expect(grantMock).toHaveBeenCalledWith("conv_abc", "dana@example.com", 2, true),
      );
    });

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
        const grantButton = screen.getByRole("button", { name: "Invite" });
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

    it.each([false, true])(
      "rebases and transforms file links and preserves the file target in the app QR code (Factory project: %s)",
      async (factory) => {
        listMock.mockResolvedValue(grantList([]));
        if (factory) {
          useSessionMock.mockReturnValue({
            session: sessionWith({
              workspace: "/repo",
              shareWorkspaceFiles: true,
              projectId: "project",
            }),
            isLoading: false,
            error: null,
          });
        }
        const filePath = "artifacts/report #1.html";
        const query = new URLSearchParams({ file: filePath, fullscreen: "1" }).toString();
        const transform = vi.fn((path: string) => `https://host.example.com:8443/embed#${path}`);
        transformLinkMock.mockReturnValue(transform);
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.assign(navigator, { clipboard: { writeText } });

        render(
          <MemoryRouter>
            <RoutingProvider value={basenamedRouting("/workspace/omni")}>
              <PermissionsModal
                sessionId="conv_abc"
                filePath={filePath}
                open={true}
                onOpenChange={() => {}}
              />
            </RoutingProvider>
          </MemoryRouter>,
          { wrapper: createWrapper(factory ? factoryProjectClient() : undefined) },
        );
        // A Factory session's people come from its project, but its file link, notice and QR stay.
        expect(screen.queryByRole("link", { name: "Project Share" }) !== null).toBe(factory);
        expect(screen.getByRole("note")).toHaveTextContent(
          "Shares the entire session and all its files",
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
      },
    );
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
      "Viewers can't see this session's files. Turn on Viewers can see files in this session's Share dialog to share this file.";

    it("grants nothing, by invite, level change or General access, once the files aren't shared", async () => {
      await renderFileShare({ cached: true, fresh: false });
      fireEvent.change(screen.getByPlaceholderText("alice@example.com"), {
        target: { value: "carol" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
      expect(await screen.findByText(NOT_SHARED)).toBeInTheDocument();

      pickRole(screen.getByRole("combobox", { name: "Permission level for alice" }), "Editor");
      await setGeneralAccess(true);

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
            "Link copied, but it won't open for anyone else until Viewers can see files is turned on in this session's Share dialog.",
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
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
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
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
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
          "Couldn't check whether Viewers can see files: Service unavailable",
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
      fireEvent.click(screen.getByRole("button", { name: "Invite" }));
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
    const viewerGrant = { user_id: "bob@example.com", conversation_id: "conv_abc", level: 1 };
    const editorGrant = { user_id: "carol@example.com", conversation_id: "conv_abc", level: 2 };

    function renderFilesSwitch(
      grants: api.Permission[],
      shareWorkspaceFiles: boolean,
      factory = false,
    ) {
      listMock.mockResolvedValue(grantList(grants));
      useSessionMock.mockReturnValue({
        session: sessionWith({
          workspace: "/repo",
          shareWorkspaceFiles,
          ...(factory ? { projectId: "project" } : {}),
        }),
        isLoading: false,
        error: null,
      });
      render(
        <MemoryRouter>
          <PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />
        </MemoryRouter>,
        { wrapper: factory ? createWrapper(factoryProjectClient()) : createInfoWrapper({}) },
      );
    }

    it("says it has no effect while nobody is a Viewer, but can still be turned on", async () => {
      renderFilesSwitch([editorGrant], false);

      await screen.findByText("carol@example.com");
      const section = screen.getByTestId("share-workspace-files");
      expect(within(section).getByTestId("share-files-hint")).toHaveTextContent(
        "Nobody is a Viewer yet, so this has no effect until you add one.",
      );
      // Share file needs the files shared before it invites anyone.
      fireEvent.click(within(section).getByRole("switch"));
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
      );
    });

    it.each([
      ["a person", [viewerGrant]],
      ["general access", [{ ...viewerGrant, user_id: "__public__" }]],
    ])("says what Viewers see once %s is a Viewer", async (_who, grants) => {
      renderFilesSwitch([editorGrant, ...grants], false);

      await screen.findByText("carol@example.com");
      const hint = within(screen.getByTestId("share-workspace-files")).getByTestId(
        "share-files-hint",
      );
      await waitFor(() =>
        expect(hint).toHaveTextContent("Viewers see the chat but not the files."),
      );
    });

    it("comes after the people with access and general access", async () => {
      renderFilesSwitch([viewerGrant], false);

      await screen.findByText("bob@example.com");
      expect(
        screen.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent),
      ).toEqual(["People with access", "General access", "Files in this session's folder"]);
    });

    it("stays in a Factory project's session, whose people come from Project Share", async () => {
      renderFilesSwitch([viewerGrant], false, true);

      expect(await screen.findByRole("link", { name: "Project Share" })).toHaveAttribute(
        "href",
        "/projects/Work?projectId=project&share=open",
      );
      expect(
        screen.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent),
      ).toEqual(["People with access", "Files in this session's folder"]);
      // The project's Share decides who has access: no session grants are read or added here.
      expect(listMock).not.toHaveBeenCalled();
      expect(screen.queryByPlaceholderText("alice@example.com")).toBeNull();
      const section = screen.getByTestId("share-workspace-files");
      expect(within(section).getByTestId("share-files-hint")).toHaveTextContent(
        "Viewers see the chat but not the files.",
      );
      fireEvent.click(within(section).getByRole("switch", { name: "Viewers can see files" }));
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_abc", { shareWorkspaceFiles: true }),
      );
    });

    it("names the switch after its setting", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/tmp/workspace" }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      expect(
        await screen.findByRole("switch", { name: "Viewers can see files" }),
      ).toBeInTheDocument();
    });

    it("opens on the person field, not the files info button", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/tmp/workspace" }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      expect(screen.getByPlaceholderText("alice@example.com")).toHaveFocus();
      expect(screen.queryByRole("tooltip")).toBeNull();
    });

    // With the add form blocked, the files info button is the first tabbable control, after the
    // disabled General access switch. Opening focus on it would open its tooltip unasked.
    it("keeps the files tooltip closed on open when the add form is blocked", async () => {
      listMock.mockResolvedValue(grantList([]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/home/alice", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });

      render(
        <PermissionsModal
          sessionId="conv_abc"
          workspace="/home/alice"
          open={true}
          onOpenChange={() => {}}
        />,
        {
          wrapper: createInfoWrapper({
            sharing_mode: "restricted_read_only",
            public_sharing_enabled: true,
          }),
        },
      );

      await waitFor(() => expect(listMock).toHaveBeenCalled());
      expect(screen.getByPlaceholderText("alice@example.com")).toBeDisabled();
      expect(screen.getByRole("switch", { name: "General access" })).toBeDisabled();
      const info = screen.getByRole("button", { name: "About file access by role" });
      expect(info).not.toHaveFocus();
      expect(screen.getByRole("dialog")).toContainElement(document.activeElement as HTMLElement);
      expect(screen.queryByRole("tooltip")).toBeNull();

      info.focus();
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Commenters always see files and can comment.",
      );
    });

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
      listMock.mockResolvedValue(grantList([viewerGrant]));
      useSessionMock.mockReturnValue({
        session: sessionWith({ workspace: "/repo", shareWorkspaceFiles: false }),
        isLoading: false,
        error: null,
      });

      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({}),
      });

      await screen.findByText("bob@example.com");
      const toggle = screen.getByRole("switch", { name: "Viewers can see files" });
      expect(toggle).toHaveAccessibleDescription(
        "The file tree, diffs and search. Applies to every Viewer, including general access. Commenters and Editors always see files.",
      );
      expect(toggle).toHaveAttribute("aria-checked", "false");
      expect(toggle).toBeEnabled();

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

  describe("role menus", () => {
    it("say what each role lets someone do", async () => {
      listMock.mockResolvedValue(grantList([]));
      render(<PermissionsModal sessionId="conv_abc" open={true} onOpenChange={() => {}} />, {
        wrapper: createWrapper(),
      });

      // A session's role pickers are native selects; each option's title says what the role
      // lets someone do.
      const select = await screen.findByRole("combobox", { name: "New user permission" });
      expect(select.tagName).toBe("SELECT");
      expect(select).toHaveDisplayValue("Viewer");
      expect(within(select).getByRole("option", { name: "Viewer" })).toHaveAccessibleDescription(
        /Can't send messages\. Sees files only if Viewers can see files is on\./,
      );
      expect(within(select).getByRole("option", { name: "Editor" })).toHaveAccessibleDescription(
        /send messages, approve tool calls, edit files, open terminals and merge PRs/,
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

    it("lists grantees by name with Viewer as the only role", async () => {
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
      // No role picker: both rows and the add form show a fixed Viewer.
      expect(screen.queryAllByRole("combobox")).toHaveLength(0);
      expect(screen.getAllByText("Viewer")).toHaveLength(3);
    });

    it("keeps its level widths when the server enables comment sharing", async () => {
      listAutomationMock.mockResolvedValue(grantList([grantee("team-b")]));
      const automation: SharedAutomation = {
        id: "st_1",
        name: "Nightly triage",
        sessionMode: "new",
      };

      render(<PermissionsModal automation={automation} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ scheduled_task_sharing: true, comment_sharing_enabled: true }),
      });

      await screen.findByText("team-b");
      // An automation never offers Commenter, so its row stays aligned with the column header.
      const rowLevel = screen.getByText("Viewer", { selector: "span" });
      expect(rowLevel).toHaveClass("w-28");
      expect(rowLevel).not.toHaveClass("w-32");
      expect(screen.getByText("Viewer", { selector: "p" })).toHaveClass("w-24");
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
            "Each run's session is shared with the people below, as Viewers.",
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
      expect(screen.getAllByText("Viewer")).toHaveLength(2);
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
      const template = {
        ...space,
        share_mode: "template" as const,
        template_id: "tpl-1",
        published_revision: "rev-1",
      };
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
      // Template sharing grants only template use, so the copy names no other level.
      expect(screen.queryByText(/Can view lets people use it/)).toBeNull();
      expect(screen.queryByText(/Can manage also lets/)).toBeNull();
      expect(
        screen.getByText(
          /make a space of their own from its published page, guide and sample data/,
        ),
      ).toBeInTheDocument();
      expect(screen.getByText("Its code and guide are copied")).toBeInTheDocument();
      expect(screen.getByText(/live records aren't copied/)).toBeInTheDocument();
      expect(screen.queryByText("They will see its records")).toBeNull();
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
      "offers no share-mode choice where sharing is %s",
      async (mode) => {
        listSpaceMock.mockResolvedValue(grantList([]));
        render(<PermissionsModal space={space} open onOpenChange={() => {}} />, {
          wrapper: createInfoWrapper({ ...TEMPLATES, sharing_mode: mode }),
        });
        expect(
          await screen.findByRole("heading", { name: "Share this space" }),
        ).toBeInTheDocument();
        expect(screen.queryByRole("radiogroup", { name: "Share as" })).toBeNull();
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

    it("offers the template link where grants aren't kept here", async () => {
      listSpaceMock.mockClear();
      const template = { ...space, share_mode: "template" as const, template_id: "tpl-1" };
      render(<PermissionsModal space={template} open onOpenChange={() => {}} />, {
        wrapper: createInfoWrapper({ ...TEMPLATES, space_sharing: false }),
      });
      expect(await screen.findByRole("button", { name: "Copy template link" })).toBeInTheDocument();
      expect(screen.queryByRole("radiogroup", { name: "Share as" })).toBeNull();
      expect(screen.queryByPlaceholderText("alice@example.com")).toBeNull();
      expect(listSpaceMock).not.toHaveBeenCalled();
    });

    it("has no way to change how a space is shared, in either mode", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 1, "Bob")]));
      const { unmount } = render(
        <PermissionsModal space={{ ...space, share_mode: "space" }} open onOpenChange={() => {}} />,
        { wrapper: createInfoWrapper(TEMPLATES) },
      );
      expect(await screen.findByText("Bob")).toBeInTheDocument();
      expect(screen.queryByRole("radio", { name: "Space" })).toBeNull();
      expect(screen.queryByRole("radio", { name: "Template" })).toBeNull();
      unmount();

      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 0, "Bob")]));
      render(
        <PermissionsModal
          space={{ ...space, share_mode: "template", template_id: "tpl-1" }}
          open
          onOpenChange={() => {}}
        />,
        { wrapper: createInfoWrapper(TEMPLATES) },
      );
      expect(await screen.findByText("Bob")).toBeInTheDocument();
      expect(screen.queryByRole("radio", { name: "Template" })).toBeNull();
      expect(screen.queryByRole("radiogroup", { name: "Share as" })).toBeNull();
    });

    it("in space mode offers view, edit and manage, not template use", async () => {
      listSpaceMock.mockResolvedValue(grantList([grantee("bob@example.com", 1, "Bob")]));
      render(
        <PermissionsModal
          space={{ ...space, share_mode: "space", published_revision: "rev-1" }}
          open
          onOpenChange={() => {}}
        />,
        {
          wrapper: createInfoWrapper(TEMPLATES),
        },
      );

      const trigger = await screen.findByRole("combobox", { name: "New user permission" });
      await waitFor(() => expect(trigger).toBeEnabled());
      trigger.focus();
      fireEvent.keyDown(trigger, { key: "Enter" });
      expect(await screen.findByRole("option", { name: "Can manage" })).toBeInTheDocument();
      expect(screen.queryByRole("option", { name: "Can use as template" })).toBeNull();
      expect(screen.getByText("They will see its records")).toBeInTheDocument();
      expect(screen.getByText(/can see its records and comments/)).toBeInTheDocument();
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
      // Nothing is published here, so there is no data to warn about.
      expect(screen.queryByText("They will see its records")).toBeNull();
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
      expect(screen.getByRole("button", { name: /invite/i })).toBeInTheDocument();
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
