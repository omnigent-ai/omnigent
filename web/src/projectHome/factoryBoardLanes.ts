// Which of a Factory board's lanes show as narrow strips, and which lane a phone shows,
// remembered per project in this browser.

import { useState } from "react";

/** An open lane's narrowest width (min-w-52), a strip (w-12) and the gap between lanes (gap-4), in px. */
export const LANE_MIN_PX = 208;
export const LANE_STRIP_PX = 48;
export const LANE_GAP_PX = 16;
/** The lane row's padding on each side (px-4). */
export const BOARD_PADDING_PX = 16;
/** Below this the board doesn't fit lanes to its width; two open lanes need at least this. */
export const MIN_FIT_WIDTH_PX = 2 * LANE_MIN_PX + LANE_GAP_PX;

/** A person's choice per lane: true collapsed, false open. A lane they never toggled is absent. */
export type LanePreferences = Readonly<Record<string, boolean>>;

/**
 * The lanes that show as strips. A person's own choice wins. Otherwise, when the open
 * lanes don't fit *width*, lanes collapse from the right until they do; the first stays
 * open, so there's always somewhere to add work, and *keepOpen* lanes (end lanes someone
 * just opened) never collapse on their own. *strips* counts strips shown beside the
 * lanes, such as the folded Finished strip.
 */
export function collapsedLanes(
  laneIds: readonly string[],
  preferences: LanePreferences,
  width: number | null,
  strips = 0,
  keepOpen: ReadonlySet<string> = new Set(),
): Set<string> {
  const collapsed = new Set(laneIds.filter((id) => preferences[id] === true));
  // Too narrow for two open lanes: the board scrolls sideways instead.
  if (width === null || width < MIN_FIT_WIDTH_PX) return collapsed;
  const fits = () => {
    const shut = collapsed.size + strips;
    const open = laneIds.length - collapsed.size;
    const gaps = laneIds.length + strips - 1;
    return open * LANE_MIN_PX + shut * LANE_STRIP_PX + gaps * LANE_GAP_PX <= width;
  };
  for (const id of [...laneIds].slice(1).reverse()) {
    if (fits()) break;
    if (collapsed.has(id) || preferences[id] === false || keepOpen.has(id)) continue;
    collapsed.add(id);
  }
  return collapsed;
}

function storageKey(kind: string, projectId: string): string {
  return `omnigent.factoryBoard.${kind}.${projectId}`;
}

export function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    return raw === null ? fallback : (JSON.parse(raw) as T);
  } catch {
    // Storage may be unavailable or hold something else; the defaults apply.
    return fallback;
  }
}

export function writeJson(key: string, value: unknown) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Storage may be unavailable; the choice still applies until the board closes.
  }
}

/** The lane choices in *stored*, ignoring anything that isn't a lane's true or false. */
function storedPreferences(stored: unknown): LanePreferences {
  if (typeof stored !== "object" || stored === null || Array.isArray(stored)) return {};
  return Object.fromEntries(
    Object.entries(stored).filter(([, collapsed]) => typeof collapsed === "boolean"),
  );
}

/** The lanes a person opened or collapsed by hand on *projectId*'s board. */
export function useLanePreferences(projectId: string) {
  const key = storageKey("collapsed", projectId);
  const [preferences, setPreferences] = useState(() => storedPreferences(readJson(key, {})));
  const setCollapsed = (laneId: string, collapsed: boolean) => {
    // Built on the latest choices, so two toggles before a render both stay.
    setPreferences((current) => {
      const next = { ...current, [laneId]: collapsed };
      writeJson(key, next);
      return next;
    });
  };
  return [preferences, setCollapsed] as const;
}

/** The lane a phone shows on *projectId*'s board: the one last picked, while it exists. */
export function usePhoneLane(projectId: string, laneIds: readonly string[]) {
  const key = storageKey("phoneLane", projectId);
  const [picked, setPicked] = useState<string | null>(() => {
    const stored = readJson<unknown>(key, null);
    return typeof stored === "string" ? stored : null;
  });
  const lane = picked !== null && laneIds.includes(picked) ? picked : (laneIds[0] ?? null);
  const pick = (laneId: string) => {
    setPicked(laneId);
    writeJson(key, laneId);
  };
  return [lane, pick] as const;
}
