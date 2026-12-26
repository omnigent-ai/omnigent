import { describe, expect, it } from "vitest";

import { desktopAttachPath, desktopCloseState } from "./desktopProtocol";

describe("desktopAttachPath", () => {
  it("is host-scoped and slice-keyed by the host", () => {
    expect(desktopAttachPath("abc123")).toBe(
      "/v1/hosts/abc123/desktop/attach?omnigent_slice_key=abc123",
    );
  });

  it("encodes the host id", () => {
    expect(desktopAttachPath("a/b")).toBe(
      "/v1/hosts/a%2Fb/desktop/attach?omnigent_slice_key=a%2Fb",
    );
  });
});

describe("desktopCloseState", () => {
  it.each([
    [4408, "retry"],
    [4400, "wrong-replica"],
    [4503, "host-offline"],
    [4501, "unsupported"],
    [4502, "vnc-unreachable"],
    [4413, "disconnected"],
    [4429, "disconnected"],
    [4403, "disconnected"],
    [1000, "disconnected"],
    [1006, "disconnected"],
  ] as const)("maps close %i to %s", (code, kind) => {
    expect(desktopCloseState(code, "").kind).toBe(kind);
  });

  it("shows the host's reason for an unreachable VNC server", () => {
    expect(desktopCloseState(4502, "VNC server not reachable").message).toBe(
      "VNC server not reachable",
    );
  });

  it("explains a full host", () => {
    expect(desktopCloseState(4429, "too many desktop viewers").message).toMatch(/too many/i);
  });
});
