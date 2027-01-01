import type { SceneGrid } from "./types";
import atlas from "./lucide-scenes.generated.json" with { type: "json" };

// Actual Lucide geometry, compiled offline to each final native grid. The
// borderless paper plate supplies contrast without adding another icon frame.
export const ENTERPRISE_OBJECTS = Object.freeze([
  "planning",
  "fetching-data",
  "analyzing",
  "writing",
  "designing",
  "testing",
  "paused",
  "stopped",
]);
export const ENTERPRISE_ICONS = Object.freeze(
  Object.fromEntries(
    ENTERPRISE_OBJECTS.map((action) => [
      action,
      (atlas.scenes as Record<string, { icon: string; frames: Record<number, string[]> }>)[action]
        .icon,
    ]),
  ),
);

export function drawEnterpriseObject(art: SceneGrid, action: string, step: number) {
  const size = Math.floor(art.tile * 0.6),
    scene = (atlas.scenes as Record<string, { icon: string; frames: Record<number, string[]> }>)[
      action
    ];
  const grid = scene?.frames[size]?.[step];
  if (!grid) throw new RangeError(`Unknown Lucide scene/grid: ${action}/${size}/${step}`);
  const roles = { p: "_paper", i: art.layers ? "i" : "E", a: art.layers ? "o" : "O" };
  return [...grid].flatMap((role, index) =>
    role === "."
      ? []
      : [
          {
            x: index % size,
            y: Math.floor(index / size),
            role: roles[role as keyof typeof roles],
          },
        ],
  );
}
