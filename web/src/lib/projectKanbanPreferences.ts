// Per-device choice of whether a project opens its sessions board (the default)
// or keeps the folder rows and New session composer from before the board.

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
