// Where a plain click on a pull request opens it, per device. Automatic follows the server's
// `pull_request_open_in_omnigent` policy live; Omnigent and GitHub override it.

import { useMemo } from "react";

import { isFeatureEnabled } from "./capabilities";
import { useServerInfo } from "./CapabilitiesContext";
import { createStoredChoicePreference } from "./storedChoicePreference";
import { usePullRequestsV2 } from "./workspaceSurfaces";

/** Persisted as the user's choice, so renaming one is a stored-preference migration. */
export const PULL_REQUEST_OPEN_DESTINATIONS = ["omnigent", "github"] as const;

export type PullRequestOpenDestination = (typeof PULL_REQUEST_OPEN_DESTINATIONS)[number];

export const PULL_REQUEST_OPEN_INTENTS = ["automatic", ...PULL_REQUEST_OPEN_DESTINATIONS] as const;

/** What the user chose: a destination, or Automatic to follow the policy. */
export type PullRequestOpenIntent = (typeof PULL_REQUEST_OPEN_INTENTS)[number];

export const PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY = "omnigent:pull-request-open-destination";

export const pullRequestOpenIntentPreference = createStoredChoicePreference<PullRequestOpenIntent>(
  PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY,
  PULL_REQUEST_OPEN_INTENTS,
  "automatic",
);

export const PULL_REQUEST_OPEN_DESTINATION_LABELS: Record<PullRequestOpenDestination, string> = {
  omnigent: "Omnigent",
  github: "GitHub",
};

export function isPullRequestOpenIntent(value: string): value is PullRequestOpenIntent {
  return (PULL_REQUEST_OPEN_INTENTS as readonly string[]).includes(value);
}

/** The other place a pull request can open, which its hover card offers. */
export const ALTERNATE_PULL_REQUEST_OPEN_DESTINATION: Record<
  PullRequestOpenDestination,
  PullRequestOpenDestination
> = {
  omnigent: "github",
  github: "omnigent",
};

/**
 * Where a plain click opens a pull request: the user's choice where it can open there, else the
 * policy's, else on its code host, which every pull request has.
 */
export function resolvePullRequestOpenDestination({
  intent,
  automatic,
  available,
}: {
  intent: PullRequestOpenIntent;
  automatic: PullRequestOpenDestination;
  available: ReadonlySet<PullRequestOpenDestination>;
}): PullRequestOpenDestination {
  if (intent !== "automatic" && available.has(intent)) return intent;
  if (available.has(automatic)) return automatic;
  return "github";
}

/** Automatic's destination now: in Omnigent while the server's policy is on, else on GitHub. */
export function usePullRequestOpenPolicy(): PullRequestOpenDestination {
  return isFeatureEnabled(useServerInfo(), "pull_request_open_in_omnigent") ? "omnigent" : "github";
}

/** The user's choice and what Automatic gives now, where Pull Requests v2 shows. */
export interface PullRequestOpenDestinationState {
  /** Whether the choice applies here: Pull Requests v2 is on. */
  available: boolean;
  intent: PullRequestOpenIntent;
  automatic: PullRequestOpenDestination;
}

export function usePullRequestOpenDestinationState(): PullRequestOpenDestinationState {
  const available = usePullRequestsV2();
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  return useMemo(() => ({ available, intent, automatic }), [available, intent, automatic]);
}
