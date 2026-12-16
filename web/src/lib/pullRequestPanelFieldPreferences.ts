// Per-device choice of which fields the PR panel's list rows show. The title is
// always shown, so only the other fields are stored.

import { useMemo } from "react";
import { createStoredPreference } from "./storedChoicePreference";

export type PullRequestPanelField = "number" | "repository" | "status";

export const PULL_REQUEST_PANEL_FIELDS: readonly PullRequestPanelField[] = [
  "number",
  "repository",
  "status",
];

export type PullRequestPanelFields = Record<PullRequestPanelField, boolean>;

export const DEFAULT_PULL_REQUEST_PANEL_FIELDS: PullRequestPanelFields = {
  number: true,
  repository: false,
  status: true,
};

function serializeFields(fields: PullRequestPanelFields): string {
  return JSON.stringify(
    Object.fromEntries(PULL_REQUEST_PANEL_FIELDS.map((field) => [field, fields[field]])),
  );
}

// Each known field falls back to its default on its own and unknown names are dropped,
// so a stored value from another version of the field list still reads.
function parseFields(stored: string): string | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stored);
  } catch {
    return undefined;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return undefined;
  const record = parsed as Record<string, unknown>;
  return serializeFields(
    Object.fromEntries(
      PULL_REQUEST_PANEL_FIELDS.map((field) => [
        field,
        typeof record[field] === "boolean"
          ? record[field]
          : DEFAULT_PULL_REQUEST_PANEL_FIELDS[field],
      ]),
    ) as PullRequestPanelFields,
  );
}

// The canonical JSON string is the stored value, so equal choices compare equal
// for useSyncExternalStore and the default is never written.
const pullRequestPanelFieldsPreference = createStoredPreference(
  "omnigent:pull-request-panel-fields",
  parseFields,
  serializeFields(DEFAULT_PULL_REQUEST_PANEL_FIELDS),
);

/** The fields the device shows, kept current across every panel on screen. */
export function usePullRequestPanelFields(): PullRequestPanelFields {
  const stored = pullRequestPanelFieldsPreference.use();
  return useMemo(() => JSON.parse(stored) as PullRequestPanelFields, [stored]);
}

/** Persist the fields and tell every panel on screen. Storage failures are ignored. */
export function writePullRequestPanelFields(fields: PullRequestPanelFields): void {
  pullRequestPanelFieldsPreference.write(serializeFields(fields));
}
