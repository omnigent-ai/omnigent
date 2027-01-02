// Read-only "Keyboard shortcuts" overlay; rows come from the registry-backed shortcutPage.
// It binds only its own opener (⌘/Ctrl + /) and the menu event that opens it.
// Mount it once near the app shell.

import { useEffect, useMemo, useState } from "react";

import { Kbd } from "@/components/KeyboardShortcut";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useIsMainSession } from "@/hooks/useMainSession";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { readSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  isElectronShell,
  isNativeShell,
  supportsBrowser,
  supportsDesktopCommands,
} from "@/lib/nativeBridge";
import { matchesShortcut } from "@/lib/shortcuts/registry";
import {
  type ShortcutPageContext,
  type ShortcutPageGroup,
  shortcutPageGroups,
} from "@/lib/shortcuts/shortcutPage";
import { ShortcutSettingsRow } from "@/pages/settings/search/ShortcutSettingsRow";
import { usePanesViewShown } from "@/shell/panesViewGate";
import { useChatStore } from "@/store/chatStore";

// Custom event the dialog listens for, so non-adjacent surfaces (e.g. the
// account menu) can open it without threading state through the tree.
export const KEYBOARD_SHORTCUTS_EVENT = "omnigent:open-keyboard-shortcuts";

/** Dispatch the open event — used by menu entries that can't reach the state. */
export function openKeyboardShortcuts(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event(KEYBOARD_SHORTCUTS_EVENT));
}

/** What the Keyboard shortcuts page lists here, computed at render so tests can vary the runtime. */
export function useShortcutPageContext(): ShortcutPageContext {
  // Feature-based, stable per session; computed at render so tests can vary it.
  const isMobileViewport = useIsMobileViewport();
  const preventsKeyboardSubmit = isMobileViewport;
  const serverInfo = useServerInfo();
  const conversationId = useChatStore((state) => state.conversationId);
  // The Main session sends a mid-turn message at once whatever the preference, as its composer does.
  const steersInMain = useIsMainSession(conversationId);
  const alwaysSteer = useAlwaysSteer() || steersInMain;
  // The open session's main area, which may show the classic Terminal view in the panes view's place.
  const panesView = usePanesViewShown(conversationId);
  return {
    native: isNativeShell(),
    electron: isElectronShell(),
    browser: supportsBrowser(),
    submitWithModEnter: readSubmitWithModEnter(),
    preventsKeyboardSubmit,
    alwaysSteer,
    contentSearch: !isMobileViewport && isFeatureEnabled(serverInfo, "workspace_content_search"),
    grids: !isMobileViewport && isFeatureEnabled(serverInfo, "grid_sessions_display_ui"),
    splitTerminal: !isMobileViewport && isFeatureEnabled(serverInfo, "splittable_terminal_view_ui"),
    panesView,
    desktopCommands: supportsDesktopCommands(),
    siblingSessions: serverInfo !== "loading" && serverInfo.sibling_sessions === true,
    quickPick: isFeatureEnabled(serverInfo, "quick_pick_palette"),
  };
}

/** The Keyboard shortcuts page's groups here, rebuilt only when a field of the context changes. */
export function useShortcutPageGroups(): ShortcutPageGroup[] {
  // A string, since every render makes a new context object.
  const contextKey = JSON.stringify(useShortcutPageContext());
  return useMemo(
    () => shortcutPageGroups(JSON.parse(contextKey) as ShortcutPageContext),
    [contextKey],
  );
}

/**
 * The shortcut reference shared by the dialog and Settings page. The dialog
 * keeps the compact inline list; Settings uses section headings with bordered
 * list cards to match the rest of its content.
 */
export function KeyboardShortcutsList({
  variant = "compact",
  groups: shownGroups,
}: {
  variant?: "compact" | "settings";
  /** The groups to list, such as the Settings page's filtered ones; every group otherwise. */
  groups?: readonly ShortcutPageGroup[];
}) {
  const context = useShortcutPageContext();
  const groups = shownGroups ?? shortcutPageGroups(context);
  const settings = variant === "settings";
  return (
    <div className={settings ? "flex flex-col gap-10" : undefined}>
      {groups.map((group) => (
        <section key={group.title} className={settings ? "" : "mb-4 last:mb-0"}>
          <h3
            className={
              settings
                ? "mb-3 text-ui font-medium text-foreground"
                : "mb-1 text-sm font-medium text-muted-foreground"
            }
          >
            {group.title}
            {group.note ? (
              <span className="ml-1.5 font-normal text-muted-foreground/70">· {group.note}</span>
            ) : null}
          </h3>
          <ul className={settings ? "rounded-xl border border-border bg-card px-4" : undefined}>
            {group.items.map((item) => {
              const className = settings
                ? "flex items-center justify-between gap-4 border-b border-border py-4 last:border-b-0"
                : "flex items-center justify-between gap-4 border-b border-border/60 py-2.5 last:border-b-0";
              const content = (
                <>
                  <span className="text-ui text-foreground">{item.label}</span>
                  <span className="flex shrink-0 items-center gap-1">
                    {item.keys.map((key) => (
                      <Kbd key={`${item.label}-${key}`}>{key}</Kbd>
                    ))}
                    {item.alternateKeys ? (
                      <>
                        <span className="px-0.5 text-sm text-muted-foreground/70">or</span>
                        {item.alternateKeys.map((key) => (
                          <Kbd key={`${item.label}-alternate-${key}`}>{key}</Kbd>
                        ))}
                      </>
                    ) : null}
                  </span>
                </>
              );
              // Settings lists each row so search can reveal it; the dialog doesn't.
              return settings ? (
                <ShortcutSettingsRow
                  key={item.label}
                  row={item}
                  group={group}
                  className={className}
                >
                  {content}
                </ShortcutSettingsRow>
              ) : (
                <li key={item.label} className={className}>
                  {content}
                </li>
              );
            })}
          </ul>
        </section>
      ))}
    </div>
  );
}

export function KeyboardShortcutsDialog() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      // ⌘/Ctrl + / toggles the panel. Plain `/` is the composer's slash-menu
      // trigger, so require the platform command modifier and no Shift/Alt to
      // avoid clashing (only ⌘/ on macOS, only Ctrl+/ on Win/Linux).
      if (!matchesShortcut(e, "shortcuts.show")) return;
      // A focused terminal sends Ctrl+/ to its program; xterm drops ⌘/, so that still opens.
      if (e.ctrlKey && document.activeElement?.closest(".xterm")) return;
      e.preventDefault();
      setOpen((prev) => !prev);
    };
    const onOpenEvent = () => setOpen(true);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener(KEYBOARD_SHORTCUTS_EVENT, onOpenEvent);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener(KEYBOARD_SHORTCUTS_EVENT, onOpenEvent);
    };
  }, []);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Keyboard shortcuts</DialogTitle>
          <DialogDescription className="sr-only">
            The keyboard shortcuts available in the chat.
          </DialogDescription>
        </DialogHeader>
        <div className="max-h-[70vh] overflow-y-auto pr-1">
          <KeyboardShortcutsList />
        </div>
      </DialogContent>
    </Dialog>
  );
}
