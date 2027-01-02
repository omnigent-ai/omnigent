import { useEffect, useRef } from "react";

import { isMacPlatform } from "@/lib/hotkeys";
import { matchesShortcut } from "@/lib/shortcuts/registry";

type ViewMode = "chat" | "terminal" | "desktop";

const CHAT_AND_TERMINAL: readonly ViewMode[] = ["chat", "terminal"];

interface ViewModeToggleHotkeyOptions {
  enabled: boolean;
  view: ViewMode;
  /** Views to cycle through, in order; Chat and Terminal when omitted. */
  views?: readonly ViewMode[];
  setView: (view: ViewMode) => void;
}

/** The view after *view* in *views*, wrapping; the first view when *view* isn't offered. */
export function nextViewMode(view: ViewMode, views: readonly ViewMode[]): ViewMode {
  const index = views.indexOf(view);
  return views[(index + 1) % views.length] ?? "chat";
}

/** True for Cmd+Alt+\ on Apple platforms or Ctrl+Alt+\ elsewhere. */
export function isViewModeToggleHotkey(
  event: globalThis.KeyboardEvent,
  isMac = isMacPlatform(),
): boolean {
  return !event.isComposing && matchesShortcut(event, "view.mode", { mac: isMac });
}

export function useViewModeToggleHotkey(
  options: ViewModeToggleHotkeyOptions,
  isMac = isMacPlatform(),
): void {
  const latest = useRef(options);
  latest.current = options;

  useEffect(() => {
    if (!options.enabled) return;

    const handler = (event: globalThis.KeyboardEvent): void => {
      if (event.repeat || !isViewModeToggleHotkey(event, isMac)) return;
      event.preventDefault();
      event.stopPropagation();
      const { view, views, setView } = latest.current;
      setView(nextViewMode(view, views ?? CHAT_AND_TERMINAL));
    };

    // Capture before xterm can forward the chord into the active terminal.
    window.addEventListener("keydown", handler, true);
    return () => window.removeEventListener("keydown", handler, true);
  }, [isMac, options.enabled]);
}
