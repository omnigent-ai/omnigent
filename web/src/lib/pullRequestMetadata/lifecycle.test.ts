import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import type { FeatureKey, ServerInfo } from "@/lib/capabilities";
import * as capabilities from "@/lib/capabilities";

import {
  followPullRequestMetadataGate,
  pullRequestMetadataClient,
  pullRequestMetadataEnabled,
  resetPullRequestMetadataForTests,
} from "./lifecycle";
import { PULL_REQUEST_METADATA_DATABASE } from "./store";

const ON: FeatureKey[] = ["workspace_sidebar_v2", "pull_requests_v2", "pull_request_metadata_sdk"];

function info(features: FeatureKey[]): ServerInfo {
  return {
    ...SERVER_INFO_OFFLINE_FALLBACK,
    features: Object.fromEntries(features.map((feature) => [feature, true])),
  };
}

async function databaseNames(): Promise<string[]> {
  return (await indexedDB.databases()).map((database) => database.name ?? "");
}

beforeEach(() => {
  globalThis.indexedDB = new IDBFactory();
  resetPullRequestMetadataForTests();
});

afterEach(() => {
  resetPullRequestMetadataForTests();
  vi.restoreAllMocks();
});

describe("pullRequestMetadataEnabled", () => {
  it("is on only where the new pull request design shows and the flag is on", () => {
    expect(pullRequestMetadataEnabled(info(ON))).toBe(true);
    for (const missing of ON) {
      expect(pullRequestMetadataEnabled(info(ON.filter((feature) => feature !== missing)))).toBe(
        false,
      );
    }
    expect(pullRequestMetadataEnabled("loading")).toBe(false);
  });
});

describe("pullRequestMetadataClient", () => {
  it("creates nothing while the gate is off, and the client on first use once it's on", async () => {
    const open = vi.spyOn(indexedDB, "open");
    const cached = vi.spyOn(capabilities, "getCachedServerInfo");

    cached.mockReturnValue(info([]));
    expect(pullRequestMetadataClient("user-1")).toBeNull();
    expect(open).not.toHaveBeenCalled();

    cached.mockReturnValue(info(ON));
    const client = pullRequestMetadataClient("user-1");
    expect(client).not.toBeNull();
    expect(pullRequestMetadataClient("user-1")).toBe(client);
  });
});

describe("followPullRequestMetadataGate", () => {
  it("deletes the database once per page load while off, opening nothing", async () => {
    const database = await new Promise<IDBDatabase>((resolve) => {
      const request = indexedDB.open(PULL_REQUEST_METADATA_DATABASE, 1);
      request.onsuccess = () => resolve(request.result);
    });
    database.close();
    const remove = vi.spyOn(indexedDB, "deleteDatabase");
    const open = vi.spyOn(indexedDB, "open");

    followPullRequestMetadataGate(info([]));
    followPullRequestMetadataGate(info(["pull_requests_v2"]));

    expect(remove).toHaveBeenCalledOnce();
    expect(open).not.toHaveBeenCalled();
    await vi.waitFor(async () =>
      expect(await databaseNames()).not.toContain(PULL_REQUEST_METADATA_DATABASE),
    );
  });

  it("deletes it again after the gate turns on and off, and closes the open client", async () => {
    const cached = vi.spyOn(capabilities, "getCachedServerInfo").mockReturnValue(info(ON));
    const client = pullRequestMetadataClient("user-1");
    await client?.ready;
    const remove = vi.spyOn(indexedDB, "deleteDatabase");

    followPullRequestMetadataGate(info(ON));
    expect(remove).not.toHaveBeenCalled();
    cached.mockReturnValue(info([]));
    followPullRequestMetadataGate(info([]));

    expect(remove).toHaveBeenCalledOnce();
    expect(client?.persisting).toBe(false);
  });

  it("leaves the database alone for a stalled boot's stand-in or a pending read", () => {
    const remove = vi.spyOn(indexedDB, "deleteDatabase");

    followPullRequestMetadataGate(SERVER_INFO_OFFLINE_FALLBACK);
    followPullRequestMetadataGate("loading");

    expect(remove).not.toHaveBeenCalled();
  });
});
