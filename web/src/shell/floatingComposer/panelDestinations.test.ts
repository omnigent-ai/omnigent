// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  panelAllowsHost,
  panelDestinations,
  type PanelDestinationFacts,
} from "./panelDestinations";

const facts = (over: Partial<PanelDestinationFacts> = {}): PanelDestinationFacts => ({
  thisMacHostId: "host_mac",
  hosts: [
    { host_id: "host_mac", status: "online" },
    { host_id: "host_box", status: "online" },
    { host_id: "host_old", status: "offline" },
  ],
  sandboxesOffered: true,
  ...over,
});

describe("panelDestinations", () => {
  it("names this Mac's host once the shell and the server have answered", () => {
    expect(panelDestinations(facts())).toEqual({
      pending: false,
      thisMac: { hostId: "host_mac", online: true },
    });
  });

  it("waits while the shell, the host list or the server hasn't answered", () => {
    for (const over of [
      { thisMacHostId: undefined },
      { hosts: null },
      { sandboxesOffered: null },
    ] satisfies Partial<PanelDestinationFacts>[]) {
      expect(panelDestinations(facts(over)).pending).toBe(true);
    }
  });

  it("names no host when the shell can't say which is this Mac", () => {
    expect(panelDestinations(facts({ thisMacHostId: null })).thisMac).toBeNull();
  });

  it("keeps an offline this Mac, which can be started again", () => {
    const destinations = panelDestinations(
      facts({ hosts: [{ host_id: "host_mac", status: "offline" }] }),
    );
    expect(destinations.thisMac).toEqual({ hostId: "host_mac", online: false });
  });
});

describe("panelAllowsHost", () => {
  it("offers every online host and an offline this Mac, and no other offline host", () => {
    const online = { host_id: "host_box", status: "online" };
    const offlineMac = { host_id: "host_mac", status: "offline" };
    const offline = { host_id: "host_old", status: "offline" };
    expect(panelAllowsHost("host_mac", online)).toBe(true);
    expect(panelAllowsHost(null, online)).toBe(true);
    expect(panelAllowsHost("host_mac", offlineMac)).toBe(true);
    expect(panelAllowsHost("host_mac", offline)).toBe(false);
    expect(panelAllowsHost(null, offlineMac)).toBe(false);
  });
});
