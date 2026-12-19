// Where on a movable pane's toolbar a press lands: its title, the grip that moves the pane, or
// the rest of the blank space, where a double-click maximizes it. A compact toolbar's grip is
// its icon alone.

/** The toolbar's title, its icon and name: the grip a movable pane is dragged by. */
export const PANE_STRIP_GRIP_ATTRIBUTE = "data-pane-strip-grip";

/** `grip`: the title. `row`: the rest. `whole`: a row that moves from anywhere, both at once. */
export type PaneStripZone = "grip" | "row" | "whole";

/** The zone of a row whose title is its grip that a pointer over `target` is in. */
export function paneStripZone(target: EventTarget | null): PaneStripZone {
  return target instanceof Element && target.closest(`[${PANE_STRIP_GRIP_ATTRIBUTE}]`) !== null
    ? "grip"
    : "row";
}

/** Whether a press in `zone` moves the pane. */
export const zoneMoves = (zone: PaneStripZone): boolean => zone !== "row";

/** Whether a double-click in `zone` maximizes or restores the pane. */
export const zoneMaximizes = (zone: PaneStripZone): boolean => zone !== "grip";
