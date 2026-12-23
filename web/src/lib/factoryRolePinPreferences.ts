import { useCallback, useMemo, useSyncExternalStore } from "react";
import { LEAD_IDENTITY_ID, type ProjectIdentity } from "./factoryApi";
import { createStoredPreference } from "./storedChoicePreference";

type RolePins = Record<string, boolean>;
type Role = Pick<ProjectIdentity, "id" | "is_lead">;

function parsePins(stored: string): string | undefined {
  try {
    const value: unknown = JSON.parse(stored);
    if (
      value !== null &&
      typeof value === "object" &&
      !Array.isArray(value) &&
      Object.values(value).every((pin) => typeof pin === "boolean")
    )
      return stored;
  } catch {
    // Invalid preferences keep the default Lead pin.
  }
  return undefined;
}

function rolePinned(pins: RolePins | undefined, role: Role): boolean {
  return pins && Object.hasOwn(pins, role.id)
    ? pins[role.id]
    : role.is_lead || role.id === LEAD_IDENTITY_ID;
}

/** Browser-local pins shared by Team and sidebar readers, scoped to the viewer and project. */
export function useFactoryRolePins(
  projectIds: string[],
  viewerId: string | null,
  enabled: boolean,
) {
  const projectsKey = JSON.stringify(enabled && viewerId !== null ? projectIds : []);
  const preferences = useMemo(
    () =>
      (JSON.parse(projectsKey) as string[]).map((projectId) => ({
        projectId,
        preference: createStoredPreference<string>(
          `omnigent:factory-role-pins:${JSON.stringify([viewerId, projectId])}`,
          parsePins,
          "{}",
        ),
      })),
    [projectsKey, viewerId],
  );
  const subscribe = useCallback(
    (listener: () => void) => {
      const stops = preferences.map(({ preference }) => preference.subscribe(listener));
      return () => stops.forEach((stop) => stop());
    },
    [preferences],
  );
  const read = useCallback(
    () => JSON.stringify(preferences.map(({ preference }) => preference.read())),
    [preferences],
  );
  const snapshot = useSyncExternalStore(subscribe, read, () => "[]");
  const pins = useMemo(() => {
    const values = JSON.parse(snapshot) as string[];
    return new Map(
      preferences.map(({ projectId }, index) => [
        projectId,
        JSON.parse(values[index] ?? "{}") as RolePins,
      ]),
    );
  }, [snapshot, preferences]);
  const isPinned = useCallback(
    (projectId: string, role: Role) => rolePinned(pins.get(projectId), role),
    [pins],
  );
  const togglePin = useCallback(
    (projectId: string, role: Role) => {
      const preference = preferences.find((entry) => entry.projectId === projectId)?.preference;
      if (!preference) return;
      const saved = JSON.parse(preference.read()) as RolePins;
      preference.write(JSON.stringify({ ...saved, [role.id]: !rolePinned(saved, role) }));
    },
    [preferences],
  );
  return { isPinned, togglePin };
}
