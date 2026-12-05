import { describe, expect, it } from "vitest";

import {
  buildPortForwardPath,
  parsePortForwardInput,
  portForwardCloseMessage,
} from "./portForwardUrl";

describe("buildPortForwardPath", () => {
  it("builds the relay path and pins the replica with the host id", () => {
    expect(buildPortForwardPath("session-1", 3000, "host-1")).toBe(
      "/v1/sessions/session-1/resources/ports/3000/connect?omnigent_slice_key=host-1",
    );
    expect(buildPortForwardPath("session-1", 5173)).toBe(
      "/v1/sessions/session-1/resources/ports/5173/connect",
    );
  });
});

describe("parsePortForwardInput", () => {
  it("accepts any port in range", () => {
    expect(parsePortForwardInput("3000")).toEqual({ port: 3000 });
    expect(parsePortForwardInput(" 5173 ")).toEqual({ port: 5173 });
    expect(parsePortForwardInput("65535")).toEqual({ port: 65535 });
  });

  it("rejects non-numbers and out-of-range ports", () => {
    expect(parsePortForwardInput("")).toEqual({ error: "Enter a port number." });
    expect(parsePortForwardInput("abc")).toEqual({ error: "Enter a port number." });
    expect(parsePortForwardInput("0")).toEqual({ error: "Enter a port between 1 and 65535." });
    expect(parsePortForwardInput("70000")).toEqual({
      error: "Enter a port between 1 and 65535.",
    });
  });
});

describe("portForwardCloseMessage", () => {
  it("explains the common relay closes", () => {
    expect(portForwardCloseMessage(4407)).toMatch(/Nothing is listening/);
    expect(portForwardCloseMessage(4406)).toMatch(/can't be forwarded/);
    expect(portForwardCloseMessage(1008)).toMatch(/not allowed/);
    expect(portForwardCloseMessage(9999, "boom")).toBe("The forward closed: boom");
  });
});
