import { lazy, memo, Suspense } from "react";
import { KeyboardShortcutsDialog } from "@/components/KeyboardShortcutsDialog";
import { InboxQuestionNotifier } from "@/components/inbox/SessionQuestions";
import { ImportReviewGate } from "@/components/onboarding/HostImportReview";
import { Toaster } from "@/components/ui/sonner";
import { useLoadedConversationsSelector } from "@/hooks/useSidebarData";
import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { isElectronShell } from "@/lib/nativeBridge";
import { updateOverlayToastOffset } from "@/lib/updateOverlayInset";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { AppShellExtensionOverlays } from "@/shell/extensionSlots";
import { CommandPalette } from "./CommandPalette";
import { OpenSessionPublisher } from "./openSession";
import { RecentSessionsSwitcher } from "./RecentSessionsSwitcher";

// The QuickPick palette and its theme picker load only with quick_pick_palette, so the
// default bundle keeps the flagged code, and what it imports, out of the first load. The
// palette mounts closed when the flag resolves, to start loading before use.
const QuickPickCommandPalette = lazy(() =>
  import("./QuickPickCommandPalette").then((module) => ({
    default: module.QuickPickCommandPalette,
  })),
);
const FeatureFlagsPicker = lazy(() =>
  import("./FeatureFlagsPicker").then((module) => ({ default: module.FeatureFlagsPicker })),
);
const ThemePicker = lazy(() =>
  import("./ThemePicker").then((module) => ({ default: module.ThemePicker })),
);
const QuickPickShortcutHost = lazy(() =>
  import("./quickPickShortcuts/QuickPickShortcutHost").then((module) => ({
    default: module.QuickPickShortcutHost,
  })),
);
const SessionActionHost = lazy(() =>
  import("./sessionCommands/SessionActionHost").then((module) => ({
    default: module.SessionActionHost,
  })),
);
const ProjectActionHost = lazy(() =>
  import("./projectCommands/ProjectActionHost").then((module) => ({
    default: module.ProjectActionHost,
  })),
);
const RecentSessionSwitchHost = lazy(() =>
  import("./quickPickShortcuts/RecentSessionSwitchHost").then((module) => ({
    default: module.RecentSessionSwitchHost,
  })),
);

// The link picker and its ⌘K command load only with Pull Requests v2, whose list opens it.
const PullRequestLinkOverlays = lazy(() =>
  import("./pullRequestLinks/PullRequestLinkOverlays").then((module) => ({
    default: module.PullRequestLinkOverlays,
  })),
);

// Dev-only preview; lazy so the sample data never ships in production bundles.
const ImportContextPreview = import.meta.env.DEV
  ? lazy(() => import("@/components/onboarding/ImportContextPreview"))
  : null;

export interface AppShellOverlaysProps {
  serverInfo: ServerInfo | "loading";
  sessionSearch: boolean;
  commandPaletteOpen: boolean;
  setCommandPaletteOpen: (open: boolean) => void;
  toggleLeftSidebar: () => void;
  toggleRightPanel: () => void;
  /** Hides a transient left sidebar after the palette jumps to Inbox or Automations. */
  dismissTransientSidebar: () => void;
  /** Switches the open palette to searching sessions only. */
  goToSession: () => void;
  gridRoute: boolean;
  serverConversationId: string | undefined;
  updateOverlayHeight: number;
}

/**
 * App-global overlays mounted once after the shell layout: the shortcuts
 * reference, host import prompts, the command palette, the recent-sessions
 * switcher and the toast stack.
 */
export const AppShellOverlays = memo(function AppShellOverlays({
  serverInfo,
  sessionSearch,
  commandPaletteOpen,
  setCommandPaletteOpen,
  toggleLeftSidebar,
  toggleRightPanel,
  dismissTransientSidebar,
  goToSession,
  gridRoute,
  serverConversationId,
  updateOverlayHeight,
}: AppShellOverlaysProps) {
  // Both palettes take the same props; the flag picks one for ⌘K and the session switcher.
  const quickPick = isFeatureEnabled(serverInfo, "quick_pick_palette");
  const Palette = quickPick ? QuickPickCommandPalette : CommandPalette;
  const pullRequestsV2 = usePullRequestsV2();
  return (
    <>
      {/* Keyboard-shortcuts reference. Self-contained (owns its open state +
          ⌘/Ctrl+/ opener); ungated so it works on every route. */}
      <KeyboardShortcutsDialog />
      {/* Opens the import modal once per newly connected host. */}
      <ImportReviewGate />
      {/* A downstream build's app-wide overlays (see extensionSlots.tsx). The default adds none. */}
      <AppShellExtensionOverlays />
      {/* Dev-only `?import-preview` for the post-setup import modal. */}
      {ImportContextPreview && (
        <Suspense fallback={null}>
          <ImportContextPreview />
        </Suspense>
      )}
      {/* Global command palette (⌘K). Ungated so it works on every route
          and in embedded mode — the sidebar's "Search" button opens it
          there even though the ⌘K hotkey is disabled (it belongs to the
          host page). */}
      <Suspense fallback={null}>
        <Palette
          key={sessionSearch ? "sessions" : "commands"}
          sessionsOnly={sessionSearch}
          open={commandPaletteOpen}
          onOpenChange={setCommandPaletteOpen}
          onToggleLeftSidebar={toggleLeftSidebar}
          onToggleRightSidebar={toggleRightPanel}
          rightSidebarShortcutEnabled={!gridRoute}
          onGoToSession={goToSession}
          onDismissTransientSidebar={dismissTransientSidebar}
        />
      </Suspense>
      {pullRequestsV2 && (
        <Suspense fallback={null}>
          <LoadedPullRequestLinkOverlays sessionId={serverConversationId} />
        </Suspense>
      )}
      {/* ⌘K's theme and UI feature-flag pickers. */}
      {quickPick && (
        <Suspense fallback={null}>
          <ThemePicker />
          <FeatureFlagsPicker />
        </Suspense>
      )}
      {/* Carry out a session's action picked from ⌘↵ on its ⌘K row, and the project in view's.
          The key hosts get their own boundaries, so their chords work without waiting for these. */}
      {quickPick && (
        <>
          {/* Read by an action that settles after its host has gone, such as a Leave. */}
          <OpenSessionPublisher sessionId={serverConversationId ?? null} />
          <Suspense fallback={null}>
            <SessionActionHost />
            <ProjectActionHost />
          </Suspense>
          <Suspense fallback={null}>
            <QuickPickShortcutHost />
          </Suspense>
          <Suspense fallback={null}>
            <RecentSessionSwitchHost />
          </Suspense>
        </>
      )}
      {/* With quick_pick_palette on, Ctrl+Tab steps through the sidebar instead. */}
      <LoadedRecentSessionsSwitcher
        activeSessionId={serverConversationId ?? null}
        enabled={isElectronShell() && !quickPick}
      />
      {isFeatureEnabled(serverInfo, "inbox_decisions") && <InboxQuestionNotifier />}
      {/* Transient toasts (e.g. "session archived"). Mounted once here so
          any surface can fire one via showToast(). */}
      {/* Match the previous toast system's effectively unbounded stack so
          security prompts cannot be hidden behind ordinary notifications. */}
      <Toaster
        position="top-center"
        visibleToasts={100}
        offset={{
          top: "calc(1rem + var(--omnigent-safe-top))",
          right: "1rem",
          bottom: updateOverlayToastOffset(updateOverlayHeight),
        }}
        mobileOffset={{
          top: "calc(1rem + var(--omnigent-safe-top))",
          right: "1rem",
          bottom: updateOverlayToastOffset(updateOverlayHeight),
        }}
      />
    </>
  );
});

/** Reads the rows itself, so a row update re-renders the Link a PR picker but not the overlays. */
function LoadedPullRequestLinkOverlays({ sessionId }: { sessionId: string | undefined }) {
  const conversations = useLoadedConversationsSelector((loaded) => loaded.rows);
  return <PullRequestLinkOverlays conversations={conversations} sessionId={sessionId} />;
}

/**
 * Reads the rows itself, so a row update re-renders the switcher but not the
 * overlays. Disabled (outside the desktop app), it reads none.
 */
function LoadedRecentSessionsSwitcher({
  activeSessionId,
  enabled,
}: {
  activeSessionId: string | null;
  enabled: boolean;
}) {
  const conversations = useLoadedConversationsSelector((loaded) =>
    enabled ? loaded.rows : undefined,
  );
  return (
    <RecentSessionsSwitcher
      conversations={conversations}
      activeSessionId={activeSessionId}
      enabled={enabled}
    />
  );
}
