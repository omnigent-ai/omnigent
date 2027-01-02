// Which of a Factory board's lanes show as narrow strips, and which lane a phone shows,
// remembered per project in this browser.

import { useCallback, useState } from "react";

/** A person's choice per lane: true collapsed, false open. A lane they never toggled is absent. */
export type LanePreferences = Readonly<Record<string, boolean>>;

/** Only lanes a person explicitly collapsed show as strips. */
export function collapsedLanes(
  laneIds: readonly string[],
  preferences: LanePreferences,
): Set<string> {
  return new Set(laneIds.filter((id) => preferences[id] === true));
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
  const setCollapsed = useCallback(
    (laneId: string, collapsed: boolean) => {
      // Built on the latest choices, so two toggles before a render both stay.
      setPreferences((current) => {
        const next = { ...current, [laneId]: collapsed };
        writeJson(key, next);
        return next;
      });
    },
    [key],
  );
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
