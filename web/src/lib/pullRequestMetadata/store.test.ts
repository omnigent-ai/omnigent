import { describe, expect, it } from "vitest";

import { mergeEffectiveReaders, mergeSessionHosts } from "./store";

const KEY = JSON.stringify(["conv_1", "github.com", "example-org/example-repo"]);

describe("mergeEffectiveReaders", () => {
  it("compares readers only within the session's current host", () => {
    const current = { login: "active-user", hostId: "host-2", readAt: 10 };
    // The old host's clock is ahead: its later read_at says nothing about the new host's.
    const old = { login: "active-user", hostId: "host-1", readAt: 1_000_000 };
    const hosts = { conv_1: { hostId: "host-2", movedAt: 200 } };

    expect(mergeEffectiveReaders({ [KEY]: current }, { [KEY]: old }, hosts)).toEqual({
      [KEY]: current,
    });
    expect(mergeEffectiveReaders({ [KEY]: old }, { [KEY]: current }, hosts)).toEqual({
      [KEY]: current,
    });
  });

  it("takes the newer reader within one host", () => {
    const older = { login: "active-user", hostId: "host-1", readAt: 10 };
    const newer = { login: "saved-user", hostId: "host-1", readAt: 20 };

    expect(mergeEffectiveReaders({ [KEY]: older }, { [KEY]: newer })).toEqual({ [KEY]: newer });
    expect(mergeEffectiveReaders({ [KEY]: newer }, { [KEY]: older })).toEqual({ [KEY]: newer });
  });
});

describe("mergeSessionHosts", () => {
  it("keeps each session's latest move", () => {
    const merged = mergeSessionHosts(
      { conv_1: { hostId: "host-2", movedAt: 200 }, conv_2: { hostId: "host-1", movedAt: 5 } },
      { conv_1: { hostId: "host-1", movedAt: 100 }, conv_2: { hostId: "host-3", movedAt: 50 } },
    );

    expect(merged).toEqual({
      conv_1: { hostId: "host-2", movedAt: 200 },
      conv_2: { hostId: "host-3", movedAt: 50 },
    });
  });
});
