// Whether the latest input was a pointer press or a key. Browsers count focus as `:focus-visible`
// after any key press, such as Escape or a shortcut, so a control a pointer focused, directly or
// by a script it set off, can still tell the two apart.

/** Keys that move focus, so the focus they leave is the keyboard's to show. */
const FOCUS_MOVING_KEYS: ReadonlySet<string> = new Set([
  "Tab",
  "ArrowLeft",
  "ArrowRight",
  "ArrowUp",
  "ArrowDown",
  "Home",
  "End",
]);

let pointerLast = false;
let tracking = false;

/** Whether `event`'s key moves focus, as Tab and the arrow keys do; Escape and shortcuts don't. */
export function movesFocus(event: Pick<KeyboardEvent, "key">): boolean {
  return FOCUS_MOVING_KEYS.has(event.key);
}

/** Start following pointer presses and key presses, once for the page, as it boots. */
export function trackFocusOrigin(): void {
  if (tracking || typeof document === "undefined") return;
  tracking = true;
  document.addEventListener("pointerdown", () => (pointerLast = true), true);
  document.addEventListener("keydown", () => (pointerLast = false), true);
}

/**
 * Whether focus that lands now came from a pointer press: none since by a key, so focus a key
 * sends, such as Enter on a list row or a ⌘K command, is the keyboard's.
 */
export function focusFromPointer(): boolean {
  return pointerLast;
}

export function resetFocusOriginForTests(): void {
  pointerLast = false;
}
