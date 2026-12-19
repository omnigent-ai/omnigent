// How the catalog's scheduler reaches a session's host: its capabilities, read at each use,
// and one `GetPullRequestListStats` call the scheduler marks as the metadata client's.

import type { PullRequestListField } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";
import { readPullRequestRpc } from "@/lib/pullRequestRpc";
import { pullRequestHostServes } from "@/pullRequestPage/pullRequestPageRoute";

export const METADATA_CAPABILITY = "pull_request_metadata.v1";
export const REVALIDATE_CAPABILITY = "pull_request_metadata.revalidate.v1";
export const COLD_FILL_CAPABILITY = "pull_request_metadata.cold_fill.v1";

/** One pull request's validators, in the request's shape. */
export interface ValidatorsInit {
  pull: string;
  reviews: string;
  headSha: string;
  checkRuns: string[];
  status: string;
  probeChecks: boolean;
  probeReviews: boolean;
  requiredChecks: string[];
  requiredChecksKnown: boolean;
  ciGraphqlOnly: boolean;
  baseRef: string;
}

export interface ListStatsCall {
  prUrls: string[];
  revalidate: boolean;
  validators: Record<string, ValidatorsInit>;
  fields: PullRequestListField[];
}

export interface MetadataTransport {
  /** Whether the session's host lists `capability` now. */
  serves: (sessionId: string, capability: string) => boolean;
  /** One marked list-stats call; the answer's payload. */
  listStats: (sessionId: string, call: ListStatsCall) => Promise<unknown>;
}

export const hostMetadataTransport: MetadataTransport = {
  serves: pullRequestHostServes,
  listStats: (sessionId, call) =>
    readPullRequestRpc(sessionId, "getPullRequestListStats", (client) =>
      client.getPullRequestListStats({ ...call, pullRequestMetadataSdk: true }),
    ),
};
