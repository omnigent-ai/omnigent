import { useState } from "react";

/** Pane of a popup's trigger, to keep the popup off the Workspace rail's native browser view. */
export function useFlyoutBoundary<T extends HTMLElement = HTMLElement>() {
  const [trigger, setTrigger] = useState<T | null>(null);
  const boundary = trigger?.closest<HTMLElement>("[data-flyout-boundary]") ?? undefined;
  return [setTrigger, boundary] as const;
}
