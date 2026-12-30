// Per-device project board settings: whether a project opens its sessions board
// (the default), whether nested sessions get their own cards, and the lanes
// cards were moved to by hand.

import { useMemo } from "react";
import { STATUS_BUCKETS, type StatusBucket } from "@/shell/sidebarNav";
import { isFeatureEnabled } from "./capabilities";
import { useServerInfo } from "./CapabilitiesContext";
import { createStoredPreference } from "./storedChoicePreference";

function parseStoredBoolean(stored: string): boolean | undefined {
  return stored === "true" || stored === "false" ? stored === "true" : undefined;
}

export const PROJECT_KANBAN_BOARD_STORAGE_KEY = "omnigent:project-kanban-board";

export const DEFAULT_PROJECT_KANBAN_BOARD = true;

const boardPreference = createStoredPreference<boolean>(
  PROJECT_KANBAN_BOARD_STORAGE_KEY,
  parseStoredBoolean,
  DEFAULT_PROJECT_KANBAN_BOARD,
);

export const readProjectKanbanBoard = boardPreference.read;
export const writeProjectKanbanBoard = boardPreference.write;

/** Live switch value, including changes made in other windows. */
export function useProjectKanbanBoardPreference(): boolean {
  return boardPreference.use();
}

/** Whether projects open their board: the server offers it and this device keeps it on. */
export function useProjectKanbanEnabled(): boolean {
  const info = useServerInfo();
  const preferred = boardPreference.use();
  return preferred && isFeatureEnabled(info, "project_kanban");
}

export const PROJECT_KANBAN_NESTED_CARDS_STORAGE_KEY = "omnigent:project-kanban-nested-cards";

export const DEFAULT_PROJECT_KANBAN_NESTED_CARDS = false;

// Per-device choice of whether each nested session gets its own card in its own lane.
const nestedCardsPreference = createStoredPreference<boolean>(
  PROJECT_KANBAN_NESTED_CARDS_STORAGE_KEY,
  parseStoredBoolean,
  DEFAULT_PROJECT_KANBAN_NESTED_CARDS,
);

export const writeProjectKanbanNestedCards = nestedCardsPreference.write;

/** Live value of the nested-cards switch, including changes made in other windows. */
export function useProjectKanbanNestedCardsPreference(): boolean {
  return nestedCardsPreference.use();
}

/** A lane the viewer moved a session's card to, held while the session's state is unchanged. */
export interface ProjectKanbanPlacement {
  lane: StatusBucket;
  /** The session's state fingerprint when it was placed; any change releases the placement. */
  key: string;
  /** The card's head: the session itself, or its family head when moved as a family card. */
  readStateOf: string;
  /** Whether `readStateOf` was flagged unread; marking it read or unread releases the placement. */
  flaggedUnread: boolean;
  /** When it was placed, in epoch milliseconds; only the newest are kept. */
  placedAt: number;
}

export type ProjectKanbanPlacements = Readonly<Record<string, ProjectKanbanPlacement>>;

export const PROJECT_KANBAN_PLACEMENTS_STORAGE_KEY = "omnigent:project-kanban-placements";

/** Bounds the stored placements; older ones fall back to the session's live lane. */
export const PROJECT_KANBAN_PLACEMENT_LIMIT = 500;

const NO_PLACEMENTS: ProjectKanbanPlacements = {};

// Per-device lanes chosen by dragging cards, as JSON keyed by session id.
const placementsPreference = createStoredPreference<string>(
  PROJECT_KANBAN_PLACEMENTS_STORAGE_KEY,
  (stored) => stored,
  "",
);

function isPlacement(value: unknown): value is ProjectKanbanPlacement {
  if (typeof value !== "object" || value === null) return false;
  const { lane, key, readStateOf, flaggedUnread, placedAt } = value as Record<string, unknown>;
  return (
    STATUS_BUCKETS.includes(lane as StatusBucket) &&
    typeof key === "string" &&
    typeof readStateOf === "string" &&
    typeof flaggedUnread === "boolean" &&
    typeof placedAt === "number"
  );
}

/** The stored placements; unreadable storage or malformed entries are ignored. */
export function parseProjectKanbanPlacements(stored: string): ProjectKanbanPlacements {
  if (stored === "") return NO_PLACEMENTS;
  try {
    const parsed: unknown = JSON.parse(stored);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed))
      return NO_PLACEMENTS;
    return Object.fromEntries(
      Object.entries(parsed).filter((entry): entry is [string, ProjectKanbanPlacement] =>
        isPlacement(entry[1]),
      ),
    );
  } catch {
    return NO_PLACEMENTS;
  }
}

export function readProjectKanbanPlacements(): ProjectKanbanPlacements {
  return parseProjectKanbanPlacements(placementsPreference.read());
}

/** Saves the newest {@link PROJECT_KANBAN_PLACEMENT_LIMIT} placements and updates open boards. */
export function writeProjectKanbanPlacements(placements: ProjectKanbanPlacements): void {
  const kept = Object.entries(placements)
    .sort(([, a], [, b]) => b.placedAt - a.placedAt)
    .slice(0, PROJECT_KANBAN_PLACEMENT_LIMIT);
  placementsPreference.write(kept.length === 0 ? "" : JSON.stringify(Object.fromEntries(kept)));
}

/** Live placements, including changes made in other windows. */
export function useProjectKanbanPlacements(): ProjectKanbanPlacements {
  const stored = placementsPreference.use();
  return useMemo(() => parseProjectKanbanPlacements(stored), [stored]);
}
