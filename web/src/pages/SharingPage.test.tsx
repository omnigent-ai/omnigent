// Tests for the admin SharingPage (server-wide sharing-settings picker).
//
// Mock identity and sharing hooks to cover admin gating and disabled controls.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { SharingPage } from "./SharingPage";
import { TooltipProvider } from "@/components/ui/tooltip";
import * as identity from "@/lib/identity";
import * as sharingHook from "@/hooks/useSharing";
import type { SharingState } from "@/hooks/useSharing";

const serverInfoMocks = vi.hoisted(() => ({
  accountsEnabled: true,
  loginUrl: null as string | null,
  serverVersion: "0.3.0.dev0" as string | null,
  singleUser: false,
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    accounts_enabled: serverInfoMocks.accountsEnabled,
    login_url: serverInfoMocks.loginUrl,
    server_version: serverInfoMocks.serverVersion,
    single_user: serverInfoMocks.singleUser,
  }),
}));

const identityUpdates = vi.hoisted(() => new Set<() => void>());

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof identity>()),
  resolveIdentity: vi.fn(),
  getCurrentIsAdmin: vi.fn(),
  getCurrentUserId: vi.fn(),
  subscribeIdentity: (listener: () => void) => {
    identityUpdates.add(listener);
    return () => identityUpdates.delete(listener);
  },
}));

beforeEach(() => identityUpdates.clear());
vi.mock("@/hooks/useSharing", () => ({
  useSharing: vi.fn(),
  useSetSharing: vi.fn(),
}));

const setModeMutate = vi.fn();

function state(overrides: Partial<SharingState> = {}): SharingState {
  return {
    object: "sharing",
    sharing_mode: "on",
    editable: true,
    options: ["on", "read_only", "restricted_read_only", "off"],
    public_sharing_enabled: true,
    public_sharing_editable: true,
    public_sharing_max_level: "read",
    public_sharing_max_level_editable: true,
    public_sharing_max_level_options: ["read", "edit"],
    default_public_sessions: "off",
    default_public_sessions_editable: true,
    default_public_sessions_options: ["off", "sandbox", "all"],
    peer_session_messaging_enabled: true,
    peer_session_messaging_editable: true,
    sibling_session_destinations: "any_host",
    sibling_session_destinations_editable: true,
    sibling_session_destinations_options: [
      "current_host",
      "current_host_or_new_sandbox",
      "any_host",
    ],
    ...overrides,
  };
}

/** Scope options within the automatic-sharing fieldset. */
function radiosIn(group: string): HTMLInputElement[] {
  return within(screen.getByRole("radiogroup", { name: group })).getAllByRole(
    "radio",
  ) as HTMLInputElement[];
}

function renderPage() {
  return render(
    <MemoryRouter>
      <TooltipProvider>
        <SharingPage />
      </TooltipProvider>
    </MemoryRouter>,
  );
}

function setSharingState(s: SharingState | undefined, isLoading = false) {
  vi.mocked(sharingHook.useSharing).mockReturnValue({
    data: s,
    isLoading,
  } as unknown as ReturnType<typeof sharingHook.useSharing>);
}

beforeEach(() => {
  vi.mocked(identity.resolveIdentity).mockResolvedValue("admin@example.com");
  vi.mocked(identity.getCurrentIsAdmin).mockReturnValue(true);
  setModeMutate.mockReset();
  vi.mocked(sharingHook.useSetSharing).mockReturnValue({
    mutate: setModeMutate,
    isPending: false,
  } as unknown as ReturnType<typeof sharingHook.useSetSharing>);
  serverInfoMocks.accountsEnabled = true;
  serverInfoMocks.loginUrl = null;
  serverInfoMocks.serverVersion = "0.3.0.dev0";
  serverInfoMocks.singleUser = false;
});

afterEach(cleanup);

describe("SharingPage", () => {
  it("updates the public ceiling independently of the sharing mode", async () => {
    setSharingState(state());
    renderPage();
    const trigger = await screen.findByRole("combobox", { name: "Maximum public permission" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Edit" }));
    expect(setModeMutate).toHaveBeenCalledWith(
      { public_sharing_max_level: "edit" },
      expect.anything(),
    );
  });

  it("disables a deployment-managed public ceiling", async () => {
    setSharingState(state({ public_sharing_max_level_editable: false }));
    renderPage();
    expect(
      await screen.findByRole("combobox", { name: "Maximum public permission" }),
    ).toBeDisabled();
  });

  it("uses titled outlined groups and mobile description tooltips", async () => {
    setSharingState(state());

    renderPage();
    await waitFor(() => expect(screen.getByText("On")).toBeInTheDocument());

    expect(screen.getByText(/Control sharing server-wide/)).toHaveClass("max-md:hidden");
    for (const testId of ["settings-group-sharing-mode", "settings-group-public-sharing"]) {
      expect(screen.getByTestId(testId).lastElementChild).toHaveClass(
        "rounded-xl",
        "border",
        "border-border",
        "bg-card",
      );
    }

    expect(screen.getByText(/Anyone with the link can access after signing in/)).toHaveClass(
      "max-md:hidden",
    );
    const help = screen.getByRole("button", { name: "About Public access" });
    expect(help).toHaveClass("md:hidden");
    fireEvent.click(help);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Anyone with the link can access after signing in/,
    );
  });

  it("keeps the selected mode compact and describes every option in the dropdown", async () => {
    setSharingState(state({ sharing_mode: "read_only" }));

    renderPage();

    const trigger = await screen.findByRole("combobox", { name: "Session sharing mode" });
    const description = "New shares allow Read access only; Edit and Manage grants are rejected.";
    expect(trigger).toHaveTextContent(/^Read only$/);
    expect(trigger).toHaveAccessibleDescription(description);
    expect(screen.getByText(description)).toBeVisible();
    expect(screen.getByText(description)).not.toHaveClass("max-md:hidden");
    expect(screen.queryByRole("option")).not.toBeInTheDocument();

    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    const options = await screen.findAllByRole("option");
    expect(options).toHaveLength(4);
    for (const [label, optionDescription] of [
      [
        "On",
        "Users with manage access can share at read, edit, or manage level and enable public or workspace read access.",
      ],
      ["Read only", description],
      [
        "Read only (restricted)",
        "Read-only. Sessions in a home directory or the filesystem root cannot be shared.",
      ],
      ["Off", "Block new shares and hide the Share control."],
    ]) {
      const option = screen.getByRole("option", { name: label });
      expect(option).toHaveAccessibleDescription(optionDescription);
      expect(option).toHaveTextContent(optionDescription);
      expect(option).toHaveAttribute("aria-selected", String(label === "Read only"));
    }
  });

  it("calls the mutation with the chosen tier", async () => {
    setSharingState(state({ sharing_mode: "on" }));

    const view = renderPage();
    const trigger = await screen.findByRole("combobox", { name: "Session sharing mode" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Read only (restricted)" }));

    expect(setModeMutate).toHaveBeenCalledWith(
      { sharing_mode: "restricted_read_only" },
      expect.anything(),
    );

    setSharingState(state({ sharing_mode: "restricted_read_only" }));
    view.rerender(
      <MemoryRouter>
        <TooltipProvider>
          <SharingPage />
        </TooltipProvider>
      </MemoryRouter>,
    );
    expect(trigger).toHaveTextContent(/^Read only \(restricted\)$/);
    expect(trigger).toHaveAccessibleDescription(
      "Read-only. Sessions in a home directory or the filesystem root cannot be shared.",
    );
  });

  it("does not save when the current mode is selected again", async () => {
    setSharingState(state());

    renderPage();
    const trigger = await screen.findByRole("combobox", { name: "Session sharing mode" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "On" }));

    expect(setModeMutate).not.toHaveBeenCalled();
  });

  it("disables the mode dropdown while a save is pending", async () => {
    setSharingState(state());
    vi.mocked(sharingHook.useSetSharing).mockReturnValue({
      mutate: setModeMutate,
      isPending: true,
    } as unknown as ReturnType<typeof sharingHook.useSetSharing>);

    renderPage();
    expect(await screen.findByRole("combobox", { name: "Session sharing mode" })).toBeDisabled();
  });

  it("keeps the saved mode and description when saving fails", async () => {
    setSharingState(state());
    setModeMutate.mockImplementation((_update, { onError }) => onError(new Error("Save failed")));

    renderPage();
    const trigger = await screen.findByRole("combobox", { name: "Session sharing mode" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "Off" }));

    expect(screen.getByText("Save failed")).toBeInTheDocument();
    expect(trigger).toHaveTextContent(/^On$/);
    expect(trigger).toHaveAccessibleDescription(
      "Users with manage access can share at read, edit, or manage level and enable public or workspace read access.",
    );
  });

  it("is read-only with a notice when the deployment manages the mode", async () => {
    setSharingState(state({ editable: false }));

    renderPage();
    await waitFor(() =>
      expect(
        screen.getByText(/managed by this deployment and can't be changed here/i),
      ).toBeInTheDocument(),
    );

    const trigger = screen.getByRole("combobox", { name: "Session sharing mode" });
    expect(trigger).toBeDisabled();
    fireEvent.click(trigger);
    expect(screen.queryByRole("option")).not.toBeInTheDocument();
    expect(setModeMutate).not.toHaveBeenCalled();
  });

  it("shows sharing controls when identity recovers while the page stays open", async () => {
    vi.mocked(identity.resolveIdentity).mockResolvedValue(null);
    vi.mocked(identity.getCurrentUserId).mockReturnValue(null);
    vi.mocked(identity.getCurrentIsAdmin).mockReturnValue(false);
    setSharingState(state());
    const view = renderPage();
    await waitFor(() => expect(identity.resolveIdentity).toHaveBeenCalled());
    expect(
      screen.queryByRole("combobox", { name: "Session sharing mode" }),
    ).not.toBeInTheDocument();

    vi.mocked(identity.getCurrentUserId).mockReturnValue("admin");
    vi.mocked(identity.getCurrentIsAdmin).mockReturnValue(true);
    act(() => {
      for (const listener of identityUpdates) listener();
    });

    expect(
      await screen.findByRole("combobox", { name: "Session sharing mode" }),
    ).toBeInTheDocument();
    view.unmount();
    expect(identityUpdates.size).toBe(0);
  });

  it("shows a no-permission message to a non-admin", async () => {
    vi.mocked(identity.getCurrentIsAdmin).mockReturnValue(false);
    setSharingState(state());

    renderPage();

    await waitFor(() =>
      expect(
        screen.getByText("You don't have permission to manage session sharing."),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  describe("public access toggle", () => {
    it("renders an enabled, checked switch when public sharing is on and editable", async () => {
      setSharingState(state({ public_sharing_enabled: true, public_sharing_editable: true }));

      renderPage();
      await waitFor(() => expect(screen.getByText("On")).toBeInTheDocument());

      const toggle = screen.getByRole("switch", { name: /public access/i });
      expect(toggle).toBeEnabled();
      expect(toggle).toBeChecked();
    });

    it("toggling the switch calls the mutation with public_sharing", async () => {
      setSharingState(state({ public_sharing_enabled: true, public_sharing_editable: true }));

      renderPage();
      await waitFor(() => expect(screen.getByText("On")).toBeInTheDocument());

      fireEvent.click(screen.getByRole("switch", { name: /public access/i }));

      expect(setModeMutate).toHaveBeenCalledWith({ public_sharing: false }, expect.anything());
    });

    it("disables the switch (no mutation) when public access is deployment-managed", async () => {
      setSharingState(state({ public_sharing_enabled: true, public_sharing_editable: false }));

      renderPage();
      await waitFor(() => expect(screen.getByText("On")).toBeInTheDocument());

      const toggle = screen.getByRole("switch", { name: /public access/i });
      expect(toggle).toBeDisabled();
      fireEvent.click(toggle);
      expect(setModeMutate).not.toHaveBeenCalled();
    });
  });

  describe("default sharing for new sessions", () => {
    const TOGGLE = "Share new sessions by default";
    const GROUP = "Automatically share";

    it("shows only the scope options when automatic sharing is enabled", async () => {
      setSharingState(state({ default_public_sessions: "sandbox" }));

      renderPage();
      expect(await screen.findByRole("switch", { name: TOGGLE })).toBeChecked();

      const radios = radiosIn(GROUP);
      expect(radios.map((r) => r.value)).toEqual(["sandbox", "all"]);
      expect(radios.find((r) => r.value === "sandbox")!.checked).toBe(true);
      expect(screen.getByRole("radio", { name: "Managed hosts only" })).toBeChecked();
      expect(screen.getByText(/Local sessions start private/)).toBeInTheDocument();
      expect(screen.getByRole("switch", { name: TOGGLE })).toHaveAccessibleDescription(
        /New sessions allow public read access/,
      );
    });

    it("hides scope while off and enables managed hosts only by default", async () => {
      setSharingState(state());

      renderPage();
      const toggle = await screen.findByRole("switch", { name: TOGGLE });
      expect(toggle).not.toBeChecked();
      expect(screen.queryByRole("group", { name: GROUP })).not.toBeInTheDocument();
      fireEvent.click(toggle);

      expect(setModeMutate).toHaveBeenCalledWith(
        { default_public_sessions: "sandbox" },
        expect.anything(),
      );
    });

    it("calls the mutation with the chosen scope", async () => {
      setSharingState(state({ default_public_sessions: "sandbox" }));

      renderPage();
      await screen.findByRole("switch", { name: TOGGLE });

      fireEvent.click(radiosIn(GROUP).find((r) => r.value === "all")!);

      expect(setModeMutate).toHaveBeenCalledWith(
        { default_public_sessions: "all" },
        expect.anything(),
      );
    });

    it("turns automatic sharing off with the parent switch", async () => {
      setSharingState(state({ default_public_sessions: "all" }));

      renderPage();
      fireEvent.click(await screen.findByRole("switch", { name: TOGGLE }));

      expect(setModeMutate).toHaveBeenCalledWith(
        { default_public_sessions: "off" },
        expect.anything(),
      );
    });

    it("is disabled when deployment-managed", async () => {
      setSharingState(
        state({ default_public_sessions: "sandbox", default_public_sessions_editable: false }),
      );

      renderPage();
      const toggle = await screen.findByRole("switch", { name: TOGGLE });
      expect(toggle).toBeDisabled();

      const radios = radiosIn(GROUP);
      expect(radios.every((r) => r.disabled)).toBe(true);
      fireEvent.click(toggle);
      fireEvent.click(radios.find((r) => r.value === "all")!);
      expect(setModeMutate).not.toHaveBeenCalled();
    });

    it("disables both controls while a save is pending", async () => {
      setSharingState(state({ default_public_sessions: "sandbox" }));
      vi.mocked(sharingHook.useSetSharing).mockReturnValue({
        mutate: setModeMutate,
        isPending: true,
      } as unknown as ReturnType<typeof sharingHook.useSetSharing>);

      renderPage();
      expect(await screen.findByRole("switch", { name: TOGGLE })).toBeDisabled();
      expect(radiosIn(GROUP).every((r) => r.disabled)).toBe(true);
    });

    it("keeps the saved scope and shows an error when saving fails", async () => {
      setSharingState(state({ default_public_sessions: "sandbox" }));
      setModeMutate.mockImplementation((_update, { onError }) => onError(new Error("Save failed")));

      renderPage();
      await screen.findByRole("switch", { name: TOGGLE });
      fireEvent.click(screen.getByRole("radio", { name: "All sessions" }));

      expect(screen.getByText("Save failed")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "Managed hosts only" })).toBeChecked();
    });

    it("is off and hides scope while public access is off", async () => {
      setSharingState(state({ public_sharing_enabled: false, default_public_sessions: "all" }));

      const view = renderPage();
      const toggle = await screen.findByRole("switch", { name: TOGGLE });

      expect(toggle).toBeDisabled();
      expect(toggle).not.toBeChecked();
      expect(screen.queryByRole("group", { name: GROUP })).not.toBeInTheDocument();
      expect(
        screen.getByText("Turn on public access to change the default visibility."),
      ).toBeInTheDocument();
      fireEvent.click(toggle);
      expect(setModeMutate).not.toHaveBeenCalled();

      setSharingState(state({ public_sharing_enabled: true, default_public_sessions: "all" }));
      view.rerender(
        <MemoryRouter>
          <TooltipProvider>
            <SharingPage />
          </TooltipProvider>
        </MemoryRouter>,
      );

      const radios = radiosIn(GROUP);
      const restoredToggle = screen.getByRole("switch", { name: TOGGLE });
      expect(restoredToggle).toBeEnabled();
      expect(restoredToggle).toBeChecked();
      expect(radios.every((r) => !r.disabled)).toBe(true);
      expect(radios.find((r) => r.value === "all")!.checked).toBe(true);
      expect(screen.queryByText(/to change the default visibility/)).not.toBeInTheDocument();
    });
  });

  describe("peer session messaging", () => {
    const TOGGLE = "Message other sessions";

    it.each([true, false])(
      "changes messaging independently of sharing mode (enabled=%s)",
      async (enabled) => {
        setSharingState(state({ sharing_mode: "off", peer_session_messaging_enabled: enabled }));
        renderPage();
        const toggle = await screen.findByRole("switch", { name: TOGGLE });
        expect(toggle).toBeEnabled();
        expect(toggle).toHaveAttribute("aria-checked", String(enabled));
        expect(toggle).toHaveAccessibleDescription(/child-session messaging is unchanged/);
        fireEvent.click(toggle);
        expect(setModeMutate).toHaveBeenCalledWith(
          { peer_session_messaging: !enabled },
          expect.anything(),
        );
      },
    );

    it.each(["deployment", "pending"])(
      "disables messaging changes when %s blocks them",
      async (blocker) => {
        setSharingState(
          state({
            peer_session_messaging_enabled: false,
            peer_session_messaging_editable: blocker !== "deployment",
          }),
        );
        if (blocker === "pending") {
          vi.mocked(sharingHook.useSetSharing).mockReturnValue({
            mutate: setModeMutate,
            isPending: true,
          } as unknown as ReturnType<typeof sharingHook.useSetSharing>);
        }
        renderPage();
        const toggle = await screen.findByRole("switch", { name: TOGGLE });
        expect(toggle).toBeDisabled();
        expect(toggle).not.toBeChecked();
        if (blocker === "deployment") {
          expect(toggle).toHaveAccessibleDescription(/Managed by this deployment/);
        }
        fireEvent.click(toggle);
        expect(setModeMutate).not.toHaveBeenCalled();
      },
    );

    it("shows messaging the deployment keeps on as locked", async () => {
      setSharingState(
        state({ peer_session_messaging_enabled: true, peer_session_messaging_editable: false }),
      );
      renderPage();
      const toggle = await screen.findByRole("switch", { name: TOGGLE });
      expect(toggle).toBeDisabled();
      expect(toggle).toBeChecked();
      expect(toggle).toHaveAccessibleDescription(/Managed by this deployment/);
      fireEvent.click(toggle);
      expect(setModeMutate).not.toHaveBeenCalled();
    });

    it("hides the control when the server does not support it", async () => {
      setSharingState(
        state({
          peer_session_messaging_enabled: undefined,
          peer_session_messaging_editable: undefined,
        }),
      );
      renderPage();
      await screen.findByRole("combobox", { name: "Session sharing mode" });
      expect(screen.queryByRole("switch", { name: TOGGLE })).not.toBeInTheDocument();
    });

    it("keeps the saved setting and reports a failed update", async () => {
      setSharingState(state());
      setModeMutate.mockImplementation((_update, { onError }) => onError(new Error("Save failed")));
      renderPage();
      const toggle = await screen.findByRole("switch", { name: TOGGLE });
      fireEvent.click(toggle);
      expect(screen.getByText("Save failed")).toBeInTheDocument();
      expect(toggle).toBeChecked();
    });
  });

  describe("sharing off", () => {
    it("greys out public access and default visibility", async () => {
      setSharingState(
        state({
          sharing_mode: "off",
          public_sharing_enabled: true,
          default_public_sessions: "all",
        }),
      );

      renderPage();
      await waitFor(() => expect(screen.getByText("Off")).toBeInTheDocument());

      const toggle = screen.getByRole("switch", { name: /public access/i });
      expect(toggle).toBeDisabled();
      expect(toggle).not.toBeChecked();
      expect(screen.getByText("Turn sharing on to use public access.")).toBeInTheDocument();
      const defaultToggle = screen.getByRole("switch", { name: "Share new sessions by default" });
      expect(defaultToggle).toBeDisabled();
      expect(defaultToggle).not.toBeChecked();
      expect(screen.queryByRole("group", { name: "Automatically share" })).not.toBeInTheDocument();
      fireEvent.click(toggle);
      fireEvent.click(defaultToggle);
      expect(setModeMutate).not.toHaveBeenCalled();
    });
  });

  describe("waits for identity before loading settings", () => {
    const enabledArgs = () =>
      vi.mocked(sharingHook.useSharing).mock.calls.map((c) => c[0]?.enabled);

    beforeEach(() => vi.mocked(sharingHook.useSharing).mockClear());

    it("does not load while /v1/me is pending, then loads for an admin", async () => {
      let resolveMe: (id: string) => void = () => {};
      vi.mocked(identity.resolveIdentity).mockReturnValue(
        new Promise<string>((r) => {
          resolveMe = r;
        }),
      );
      setSharingState(state());

      renderPage();
      expect(enabledArgs()).toEqual(expect.arrayContaining([false]));
      expect(enabledArgs()).not.toContain(true);

      resolveMe("admin@example.com");
      await waitFor(() => expect(enabledArgs()).toContain(true));
    });

    it("never loads for a non-admin", async () => {
      vi.mocked(identity.getCurrentIsAdmin).mockReturnValue(false);
      setSharingState(undefined);

      renderPage();
      await waitFor(() =>
        expect(
          screen.getByText("You don't have permission to manage session sharing."),
        ).toBeInTheDocument(),
      );
      expect(enabledArgs().every((enabled) => enabled === false)).toBe(true);
    });
  });
});

describe("SharingPage Settings rows", () => {
  it("renders each row from its Settings catalog entry", async () => {
    setSharingState(state({ sharing_mode: "on", default_public_sessions: "sandbox" }));
    renderPage();
    await screen.findByRole("combobox", { name: "Session sharing mode" });
    for (const id of [
      "sharing-mode",
      "public-access",
      "public-max-permission",
      "default-public-sessions",
      "peer-session-messaging",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="default-public-sessions:scope"]'),
    ).not.toBeNull();
    expect(screen.getByRole("switch", { name: "Public access" })).toHaveAttribute(
      "data-settings-control",
      "public-access:",
    );
  });

  it("names the reason a row is greyed out as that row's blocked part", async () => {
    setSharingState(state({ sharing_mode: "off" }));
    renderPage();
    await screen.findByRole("switch", { name: "Public access" });
    expect(
      document.querySelector('[data-settings-control="public-access:blocked"]'),
    ).toHaveAttribute("tabindex", "0");
    expect(
      document.querySelector('[data-settings-control="default-public-sessions:blockedBySharing"]'),
    ).not.toBeNull();
  });

  it("names public access as the reason the default-sharing row is greyed out", async () => {
    setSharingState(state({ sharing_mode: "on", public_sharing_enabled: false }));
    renderPage();
    await screen.findByRole("switch", { name: "Public access" });
    expect(
      document.querySelector(
        '[data-settings-control="default-public-sessions:blockedByPublicAccess"]',
      ),
    ).toHaveAttribute("tabindex", "0");
  });
});
