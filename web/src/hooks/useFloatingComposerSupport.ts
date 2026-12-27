import { useEffect } from "react";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { floatingComposerBridge, getDesktopFeatures } from "@/lib/nativeBridge";
import { receiveLaunchNote } from "@/shell/floatingComposer/floatingLaunch";

/** The panel version this bundle renders at `/compose/floating`; the shell accepts only it. */
const FLOATING_COMPOSER_VERSION = 1;

/**
 * Tells the desktop shell that this main window's page can render the floating New Agent panel, so
 * ⇧⌘Space opens it, when `floating_composer` is on and the shell supports it. It also shows the
 * notes of the panel's launches, so each launched message stays on screen while it's posted.
 * The shell forgets both when the page is replaced, so each document announces again.
 */
export function useFloatingComposerSupport(): void {
  const enabled = isFeatureEnabled(useServerInfo(), "floating_composer");
  useEffect(() => {
    const bridge = floatingComposerBridge();
    if (!enabled || !bridge) return;
    let cancelled = false;
    let stopNotes: (() => void) | undefined;
    void getDesktopFeatures()
      .then((features) => {
        if (cancelled || features?.floatingComposer !== true) return;
        bridge.announceSupport(FLOATING_COMPOSER_VERSION);
        // After the announcement: the shell sends notes only to a page that can show the panel.
        stopNotes = bridge.onLaunchNote?.((event) => receiveLaunchNote(event));
      })
      // The bridge call can throw while the page or its preload is going away.
      .catch((err: unknown) =>
        console.warn("[floatingComposer] couldn't announce support or take launches:", err),
      );
    return () => {
      cancelled = true;
      stopNotes?.();
    };
  }, [enabled]);
}
