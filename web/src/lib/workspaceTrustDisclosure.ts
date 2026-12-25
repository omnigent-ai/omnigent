/**
 * Disclosure copy for the harnesses Omnigent launches with their workspace-trust
 * prompts answered on the user's behalf. At launch the runner marks the chosen
 * folder trusted, so the repository's own harness config and hooks run without
 * a prompt. The new-session form and the automation create/edit form show this
 * notice at creation time. It is informational and non-blocking, and a user can
 * dismiss it per folder on this browser only (no server state).
 */

import { useMemo, useSyncExternalStore } from "react";

import { createStoredPreference, type StoredPreference } from "@/lib/storedChoicePreference";

/**
 * The disclosure for a harness whose workspace trust Omnigent answers at launch.
 *
 * @param displayName - The harness's picker display name, e.g. `"Codex"`.
 * @returns The notice copy.
 */
export function workspaceTrustDisclosureCopy(displayName: string): string {
  return `Omnigent automatically trusts this folder for ${displayName} and skips its trust prompt, so the repository's ${displayName} config and hooks (including future changes to them) run without asking you first.`;
}

/**
 * The one-line label shown next to the automation form's notice; the full copy
 * stays one click away in the disclosure popover.
 *
 * @param displayName - The harness's picker display name, e.g. `"Codex"`.
 * @returns The short notice copy.
 */
export function workspaceTrustShortCopy(displayName: string): string {
  return `${displayName} trusts this folder automatically`;
}

const DISMISSED_STORAGE_KEY_PREFIX = "omnigent:workspace-trust:dismissed:";

// One preference per folder, built on demand: the dismissal lives under a
// folder-specific key, so dismissing one folder leaves every other folder's
// notice (and any other dialog's for the same folder) untouched.
const dismissedFolderPreferences = new Map<string, StoredPreference<boolean>>();

function dismissedFolderPreference(folderKey: string): StoredPreference<boolean> {
  let preference = dismissedFolderPreferences.get(folderKey);
  if (preference === undefined) {
    preference = createStoredPreference<boolean>(
      `${DISMISSED_STORAGE_KEY_PREFIX}${folderKey}`,
      // createStoredPreference stores booleans with String(), i.e. "true".
      (stored) => (stored === "true" ? true : undefined),
      false,
    );
    dismissedFolderPreferences.set(folderKey, preference);
  }
  return preference;
}

/**
 * The stable identity of the folder a session or automation runs in, shared by
 * every form that shows the notice so a dismissal made in one hides it in the
 * others for the same folder. The folder alone keys the dismissal (not the
 * harness). Returns null while no folder is resolved yet, e.g. a new automation
 * that starts on the first online host.
 *
 * @param input.hostId - The connected host the folder lives on (host mode).
 * @param input.folderPath - The directory path on that host (host mode).
 * @param input.repoUrls - The repository URLs a sandbox run clones (sandbox mode).
 * @returns The dismissal key, or null when the folder is not knowable yet.
 */
export function workspaceTrustFolderKey(input: {
  hostId?: string | null;
  folderPath?: string | null;
  repoUrls?: readonly (string | null | undefined)[] | null;
}): string | null {
  const repoUrls = (input.repoUrls ?? [])
    .map((url) => (typeof url === "string" ? url.trim() : ""))
    .filter((url) => url !== "");
  if (repoUrls.length > 0) {
    return `repo:${[...new Set(repoUrls)].sort().join(",")}`;
  }
  const folderPath = (input.folderPath ?? "").trim();
  if (folderPath === "") return null;
  const hostId = (input.hostId ?? "").trim();
  return hostId === "" ? `path:${folderPath}` : `host:${hostId}|${folderPath}`;
}

/** Whether the notice for *folderKey* is dismissed in this browser. */
export function readWorkspaceTrustDismissed(folderKey: string): boolean {
  return dismissedFolderPreference(folderKey).read();
}

/** Hide the notice for *folderKey* on this browser, across every dialog. */
export function dismissWorkspaceTrust(folderKey: string): void {
  dismissedFolderPreference(folderKey).write(true);
}

/**
 * Reactive dismissed state for *folderKey*. A null key (folder not yet
 * knowable) is never dismissed, so the notice stays as the only disclosure.
 */
export function useWorkspaceTrustDismissed(folderKey: string | null): boolean {
  const preference = useMemo(() => dismissedFolderPreference(folderKey ?? ""), [folderKey]);
  return useSyncExternalStore(preference.subscribe, preference.read, preference.read);
}

/**
 * Whether *harness* is one whose workspace trust Omnigent answers at launch.
 * *preAnsweredHarnesses* is the set the server declares through
 * ``capabilities.workspace_trust_preanswered`` on ``/v1/harnesses``
 * (see ``useWorkspaceTrustPreAnsweredHarnesses``).
 */
export function workspaceTrustPreAnswered(
  harness: string | null | undefined,
  preAnsweredHarnesses: ReadonlySet<string>,
): boolean {
  return typeof harness === "string" && preAnsweredHarnesses.has(harness);
}
