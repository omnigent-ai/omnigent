// The floating New Agent panel: the new-chat screen alone, in the desktop shell's
// panel window. Escape and the X hide it, keeping what was typed.
import { focusManager } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Toaster } from "@/components/ui/sonner";
import { floatingComposerBridge } from "@/lib/nativeBridge";
import {
  ComposerPresentationContext,
  type ComposerPresentation,
} from "@/shell/composerPresentation";
import { NewChatLandingScreen } from "@/shell/NewChatDialog";
import { FloatingComposerHeader } from "./FloatingComposerHeader";
import { launchFromPanel } from "./floatingLaunch";

export const OPEN_PAGE_ERROR = "Couldn't open that page. Open it from a main window.";

/** Open layers that take Escape themselves; while one is up, Escape doesn't hide the panel. */
const ESCAPE_OWNERS = [
  "[data-radix-popper-content-wrapper]",
  "[role='dialog'][data-state='open']",
  "[role='menu'][data-state='open']",
  "[role='listbox'][data-state='open']",
].join(", ");

function escapeOwnerIsOpen(): boolean {
  return Array.from(document.querySelectorAll(ESCAPE_OWNERS)).some(
    (layer) => layer.closest("[hidden], [aria-hidden='true']") === null,
  );
}

function dismiss() {
  floatingComposerBridge()?.dismiss();
}

// Ready is said once per document: the composer stays mounted across launches.
let readySent = false;

/** Tells the shell the composer has painted, so an open shows it without a loading state. */
function sayReady() {
  if (readySent) return;
  readySent = true;
  const send = () => floatingComposerBridge()?.ready?.();
  // A hidden window gets no frames, and nothing paints until it shows; its content is laid out.
  if (document.visibilityState === "hidden") send();
  // A frame callback runs before that frame paints; the next one runs after it has.
  else requestAnimationFrame(() => requestAnimationFrame(send));
}

/**
 * Holds back interval refetches until the panel is first shown. The shell builds the panel hidden
 * ahead of the first open, and a hidden window it never showed still reports itself visible, so
 * without this every poll ran for a panel nobody opened. Queries still fetch once as they mount,
 * so the first open shows loaded data; from then on polling follows the document's visibility,
 * as in any tab.
 */
function pausePollingUntilShown() {
  focusManager.setFocused(false);
  let stopShown: (() => void) | undefined;
  const release = () => {
    stopShown?.();
    window.removeEventListener("focus", release);
    focusManager.setFocused(undefined);
  };
  stopShown = floatingComposerBridge()?.onShown?.(release);
  // An older shell never says it showed the panel, and a word sent while this page loaded is
  // lost; the window taking the focus stands in.
  window.addEventListener("focus", release);
  return release;
}

export function FloatingComposerPage() {
  // A delivered launch starts a fresh composer; a failed one keeps the prompt where it was.
  const [generation, setGeneration] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // Only the latest launch's outcome counts, so an older one can't clear a newer prompt.
  const latestLaunch = useRef(0);
  const shownListeners = useRef(new Set<() => void>());
  const presentation = useMemo<ComposerPresentation>(
    () => ({
      kind: "floating",
      launch: (request) => {
        const launchNumber = ++latestLaunch.current;
        setError(null);
        // Never rejects: every failure comes back as the outcome's error.
        void launchFromPanel(request).then((outcome) => {
          if (launchNumber !== latestLaunch.current) return;
          if (outcome.freshComposer) setGeneration((current) => current + 1);
          setError(outcome.error);
        });
      },
      onFilePicker: (state) => floatingComposerBridge()?.filePicker(state),
      subscribeShown: (listener) => {
        shownListeners.current.add(listener);
        return () => shownListeners.current.delete(listener);
      },
      openAppPage: (page) => {
        void Promise.resolve()
          .then(() => floatingComposerBridge()?.openInMainWindow(page))
          .catch(() => null)
          .then((opened) => {
            if (!opened?.ok) setError(OPEN_PAGE_ERROR);
          });
      },
    }),
    [],
  );

  // New Chat renders its composer synchronously, so it's on screen by the time this runs.
  useEffect(sayReady, []);

  // The prompt takes the keyboard whenever the panel does: on the shell's word, or on this
  // document's first render if the panel is already up (a word sent before then is lost).
  useEffect(() => {
    const announce = () => {
      for (const listener of shownListeners.current) listener();
    };
    if (document.visibilityState === "visible") announce();
    const onShown = floatingComposerBridge()?.onShown;
    if (onShown) return onShown(announce);
    // An older shell never says so; a window taking focus with nothing focused in it stands in.
    const onWindowFocus = () => {
      if (document.activeElement === document.body) announce();
    };
    window.addEventListener("focus", onWindowFocus);
    return () => window.removeEventListener("focus", onWindowFocus);
  }, []);

  useEffect(pausePollingUntilShown, []);

  // Escape hides the panel, after any open picker or menu has taken its own Escape.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
      if (escapeOwnerIsOpen()) return;
      dismiss();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  return (
    <div className="flex h-dvh flex-col overflow-hidden bg-background text-foreground">
      <FloatingComposerHeader onClose={dismiss} />
      {error === null ? null : (
        <Alert
          variant="destructive"
          className="mx-3 mt-2 w-auto"
          data-testid="floating-launch-error"
        >
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      <main className="flex min-h-0 flex-1 flex-col">
        <ComposerPresentationContext.Provider value={presentation}>
          <NewChatLandingScreen key={generation} />
        </ComposerPresentationContext.Provider>
      </main>
      {/* The app shell's toaster isn't mounted here. */}
      <Toaster position="top-center" />
    </div>
  );
}
