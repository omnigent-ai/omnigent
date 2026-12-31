// Allows focused-frame calls during a rate-limited activation window. designs/SPACES.md
// explains each condition.

const MIN_CALL_INTERVAL_MS = 1000;
// About how long browsers keep transient activation after a click.
const ACTIVATION_WINDOW_MS = 5000;
// How often the gate looks for an old activation to end after focus was put back in the frame.
const ACTIVATION_POLL_MS = 100;
const HOST_GESTURES = ["pointerdown", "mousedown", "touchstart", "keydown"] as const;

export interface SpaceGestureGate {
  /** Whether a call that acts for the viewer may run now; a true answer uses up the gesture. */
  claim: () => boolean;
  /** Whether focus is inside the space's frame, where a selection the frame reports can come from. */
  frameFocused: () => boolean;
  /**
   * For focus the host itself puts in the frame (or asks the frame to take) without a gesture:
   * focus arriving there in the next `ms` counts only once the page has been seen without
   * activation. A call then needs a new activation, which can only come from inside the frame.
   */
  ignoreFrameFocusFor: (ms: number) => void;
  dispose: () => void;
}

export interface SpaceGestureGateOptions {
  /** Holds the space's frame element and nothing else. Focus moves here after each decision. */
  frameHost: HTMLElement;
  /** Whether the page has transient activation; `null` when the browser can't tell. */
  hasActivation?: () => boolean | null;
  now?: () => number;
}

function pageHasActivation(): boolean | null {
  const activation = (navigator as { userActivation?: { isActive: boolean } }).userActivation;
  return activation ? activation.isActive : null;
}

export function createSpaceGestureGate({
  frameHost,
  hasActivation = pageHasActivation,
  now = Date.now,
}: SpaceGestureGateOptions): SpaceGestureGate {
  const ownerDocument = frameHost.ownerDocument;
  // Event order, not time: a Tab key press and the focus it moves can share a millisecond.
  let sequence = 0;
  let focusedAt: number | null = null;
  let focusedAtTime = Number.NEGATIVE_INFINITY;
  let lastHostGesture = 0;
  let ignoreUntil = Number.NEGATIVE_INFINITY;
  // Set while returned focus waits for the activation that was there before it to end.
  let returnedAt: number | null = null;
  let poll: ReturnType<typeof setInterval> | undefined;
  let lastCallAt = Number.NEGATIVE_INFINITY;

  const frameFocused = () => {
    const active = ownerDocument.activeElement;
    return active !== null && active !== frameHost && frameHost.contains(active);
  };
  const stopWaiting = () => {
    returnedAt = null;
    clearInterval(poll);
    poll = undefined;
  };
  const countReturnedFocus = () => {
    if (returnedAt === null || hasActivation() !== false) return;
    focusedAt = returnedAt;
    stopWaiting();
  };
  const onFrameFocus = () => {
    sequence += 1;
    if (now() < ignoreUntil) {
      focusedAt = null;
      if (hasActivation() === null) {
        // This browser can't show an activation ending, so only focus arriving again counts.
        stopWaiting();
        return;
      }
      returnedAt = sequence;
      poll ??= setInterval(countReturnedFocus, ACTIVATION_POLL_MS);
      countReturnedFocus();
      return;
    }
    stopWaiting();
    focusedAt = sequence;
    focusedAtTime = now();
  };
  const onFocusIn = (event: FocusEvent) => {
    if (event.target !== frameHost) onFrameFocus();
  };
  // Chrome fires no focusin on the frame element when a click moves focus into the frame; Omnigent's
  // window only loses focus, with the frame already its active element. Element blur events do not
  // bubble, so this non-capturing listener hears only the window's own.
  const view = ownerDocument.defaultView;
  const onWindowBlur = () => {
    if (frameFocused()) onFrameFocus();
  };
  // Untrusted events count too: only Omnigent's own scripts can dispatch them in its document,
  // and counting them only makes the gate stricter.
  const onHostGesture = () => {
    sequence += 1;
    lastHostGesture = sequence;
  };

  frameHost.addEventListener("focusin", onFocusIn);
  view?.addEventListener("blur", onWindowBlur);
  for (const type of HOST_GESTURES) {
    ownerDocument.addEventListener(type, onHostGesture, true);
  }

  return {
    claim: () => {
      const focused = frameFocused();
      const activation = hasActivation();
      const activated =
        activation === null ? now() - focusedAtTime <= ACTIVATION_WINDOW_MS : activation;
      const allowed =
        focused &&
        focusedAt !== null &&
        focusedAt > lastHostGesture &&
        now() - lastCallAt >= MIN_CALL_INTERVAL_MS &&
        activated;
      if (focused) {
        focusedAt = null;
        stopWaiting();
        frameHost.focus({ preventScroll: true });
      }
      if (allowed) {
        lastCallAt = now();
      }
      return allowed;
    },
    frameFocused,
    ignoreFrameFocusFor: (ms) => {
      ignoreUntil = now() + ms;
    },
    dispose: () => {
      stopWaiting();
      frameHost.removeEventListener("focusin", onFocusIn);
      view?.removeEventListener("blur", onWindowBlur);
      for (const type of HOST_GESTURES) {
        ownerDocument.removeEventListener(type, onHostGesture, true);
      }
    },
  };
}
