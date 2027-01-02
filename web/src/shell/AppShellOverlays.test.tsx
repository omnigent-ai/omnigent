import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ServerInfo } from "@/lib/capabilities";
import type { AppShellOverlaysProps } from "./AppShellOverlays";

// The flag only chooses the palette; each palette's behavior has its own suites.
vi.mock("./CommandPalette", () => ({
  CommandPalette: ({ sessionsOnly }: { sessionsOnly?: boolean }) => (
    <div data-testid="cmdk-palette" data-sessions-only={String(Boolean(sessionsOnly))} />
  ),
}));
vi.mock("@/components/KeyboardShortcutsDialog", () => ({ KeyboardShortcutsDialog: () => null }));
vi.mock("@/components/onboarding/HostImportReview", () => ({
  ImportReviewGate: () => <div data-testid="import-review-gate" />,
}));
vi.mock("./RecentSessionsSwitcher", () => ({
  RecentSessionsSwitcher: ({ enabled }: { enabled: boolean }) => (
    <div data-testid="recent-sessions-switcher" data-enabled={String(enabled)} />
  ),
}));
// The desktop shell, where the recent switcher takes Ctrl+Tab.
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  isElectronShell: () => true,
}));
vi.mock("./openSession", () => ({
  OpenSessionPublisher: ({ sessionId }: { sessionId: string | null }) => (
    <div data-testid="open-session-publisher" data-session={sessionId ?? ""} />
  ),
}));

afterEach(cleanup);
// Which flagged modules this case imported. Each case loads the shell and these mocks afresh,
// so a flag-on case can't hide or cause a load in a later one.
const loaded = new Set<string>();
beforeEach(() => {
  vi.resetModules();
  loaded.clear();
  vi.doMock("./QuickPickCommandPalette", () => {
    loaded.add("QuickPickCommandPalette");
    return {
      QuickPickCommandPalette: ({ sessionsOnly }: { sessionsOnly?: boolean }) => (
        <div data-testid="quick-pick-palette" data-sessions-only={String(Boolean(sessionsOnly))} />
      ),
    };
  });
  vi.doMock("./ThemePicker", () => {
    loaded.add("ThemePicker");
    return { ThemePicker: () => <div data-testid="theme-picker" /> };
  });
  vi.doMock("./sessionCommands/SessionActionHost", () => {
    loaded.add("SessionActionHost");
    return { SessionActionHost: () => <div data-testid="session-action-host" /> };
  });
  vi.doMock("./projectCommands/ProjectActionHost", () => {
    loaded.add("ProjectActionHost");
    return { ProjectActionHost: () => <div data-testid="project-action-host" /> };
  });
  vi.doMock("./quickPickShortcuts/RecentSessionSwitchHost", () => {
    loaded.add("RecentSessionSwitchHost");
    return { RecentSessionSwitchHost: () => <div data-testid="recent-session-switch-host" /> };
  });
  vi.doMock("./quickPickShortcuts/QuickPickShortcutHost", () => {
    loaded.add("QuickPickShortcutHost");
    return { QuickPickShortcutHost: () => <div data-testid="quick-pick-shortcut-host" /> };
  });
  vi.doMock("./pullRequestLinks/PullRequestLinkOverlays", () => {
    loaded.add("PullRequestLinkOverlays");
    return {
      PullRequestLinkOverlays: ({ sessionId }: { sessionId?: string }) => (
        <div data-testid="pull-request-link-overlays" data-session={sessionId ?? ""} />
      ),
    };
  });
});

async function renderOverlays(
  features: Record<string, boolean> | "loading",
  sessionSearch = false,
) {
  const serverInfo =
    features === "loading" ? ("loading" as const) : ({ features } as unknown as ServerInfo);
  const props: AppShellOverlaysProps = {
    serverInfo,
    sessionSearch,
    commandPaletteOpen: true,
    setCommandPaletteOpen: vi.fn(),
    toggleLeftSidebar: vi.fn(),
    toggleRightPanel: vi.fn(),
    dismissTransientSidebar: vi.fn(),
    goToSession: vi.fn(),
    gridRoute: false,
    serverConversationId: "c1",
    updateOverlayHeight: 0,
  };
  const { AppShellOverlays } = await import("./AppShellOverlays");
  const { CapabilitiesProvider } = await import("@/lib/CapabilitiesContext");
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={serverInfo}>
        <AppShellOverlays {...props} />
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("AppShellOverlays recent sessions switcher", () => {
  it.each([
    ["off", { quick_pick_palette: false }, "true"],
    ["on", { quick_pick_palette: true }, "false"],
  ] as const)(
    "takes Ctrl+Tab in the desktop app only with quick_pick_palette %s",
    async (_state, features, enabled) => {
      const { getByTestId } = await renderOverlays(features);
      expect(getByTestId("recent-sessions-switcher").dataset.enabled).toBe(enabled);
    },
  );
});

describe("AppShellOverlays palette flag", () => {
  const notOn = [
    ["off", { quick_pick_palette: false }],
    ["missing, as on an older server", {}],
    ["unknown while server info loads", "loading" as const],
  ] as const;
  it.each(
    notOn.flatMap(([state, features]) =>
      [false, true].map((sessionSearch) => [state, features, sessionSearch] as const),
    ),
  )(
    "keeps the current palette when the flag is %s (sessions only: %s)",
    async (_state, features, sessionSearch) => {
      const { getByTestId, queryByTestId } = await renderOverlays(features, sessionSearch);
      expect(getByTestId("cmdk-palette").dataset.sessionsOnly).toBe(String(sessionSearch));
      expect(queryByTestId("quick-pick-palette")).toBeNull();
      expect(queryByTestId("theme-picker")).toBeNull();
      expect(queryByTestId("open-session-publisher")).toBeNull();
      // Without the flag, neither the QuickPick palette nor its theme picker is even fetched.
      expect([...loaded]).toEqual([]);
    },
  );

  it.each([false, true])(
    "shows the QuickPick palette when the flag is on (sessions only: %s)",
    async (sessionSearch) => {
      const { findByTestId, queryByTestId } = await renderOverlays(
        { quick_pick_palette: true },
        sessionSearch,
      );
      expect((await findByTestId("quick-pick-palette")).dataset.sessionsOnly).toBe(
        String(sessionSearch),
      );
      expect(await findByTestId("theme-picker")).toBeTruthy();
      expect(queryByTestId("cmdk-palette")).toBeNull();
      expect(await findByTestId("session-action-host")).toBeTruthy();
      expect(await findByTestId("project-action-host")).toBeTruthy();
      expect(await findByTestId("quick-pick-shortcut-host")).toBeTruthy();
      expect(await findByTestId("recent-session-switch-host")).toBeTruthy();
      expect((await findByTestId("open-session-publisher")).dataset.session).toBe("c1");
      expect([...loaded].sort()).toEqual([
        "ProjectActionHost",
        "QuickPickCommandPalette",
        "QuickPickShortcutHost",
        "RecentSessionSwitchHost",
        "SessionActionHost",
        "ThemePicker",
      ]);
    },
  );
});

describe("AppShellOverlays pull request link picker", () => {
  it("mounts the picker and its ⌘K command with Pull Requests v2", async () => {
    const { findByTestId } = await renderOverlays({
      workspace_sidebar_v2: true,
      pull_requests_v2: true,
    });
    // The session in view reaches the picker, which ⌘K links a PR to.
    expect((await findByTestId("pull-request-link-overlays")).dataset.session).toBe("c1");
    expect([...loaded]).toEqual(["PullRequestLinkOverlays"]);
  });

  it.each([
    ["off", { workspace_sidebar_v2: true, pull_requests_v2: false }],
    ["on without the tabs sidebar", { workspace_sidebar_v2: false, pull_requests_v2: true }],
  ] as const)("doesn't load it with Pull Requests v2 %s", async (_state, features) => {
    const { queryByTestId } = await renderOverlays(features);
    // Let any lazy import start and settle, so a load the gate missed would show here.
    await act(async () => {
      await vi.dynamicImportSettled();
    });
    expect(queryByTestId("pull-request-link-overlays")).toBeNull();
    expect([...loaded]).toEqual([]);
  });
});

describe("AppShellOverlays import review", () => {
  // Embedded pages too: the desktop app shows a managed server inside the workspace UI.
  it("always mounts the import review gate", async () => {
    const { getByTestId } = await renderOverlays({});
    expect(getByTestId("import-review-gate")).toBeTruthy();
  });
});

describe("AppShellOverlays extension slot", () => {
  afterEach(() => {
    vi.doUnmock("@/shell/extensionSlots");
  });

  it("mounts a downstream build's app-wide overlays right after the import review gate", async () => {
    vi.doMock("@/shell/extensionSlots", () => ({
      AppShellExtensionOverlays: () => <div data-testid="extension-overlays" />,
    }));
    const { getByTestId } = await renderOverlays({});
    expect(getByTestId("import-review-gate").nextElementSibling).toBe(
      getByTestId("extension-overlays"),
    );
  });
});
