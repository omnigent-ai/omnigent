import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ACTION_TIMEOUT_MS, submitAction } from "./actions";

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>();

// A request that never answers until its signal aborts it.
function hang(_input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () =>
      reject(new DOMException("The operation was aborted.", "AbortError")),
    );
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("submitAction", () => {
  it("gives up on a request that doesn't answer within 30 s, retrying once with the same action id", async () => {
    fetchMock.mockImplementation(hang);

    const pending = submitAction("conv_1", "inst_1", {
      revision: 1,
      componentId: "submit",
      name: "submit",
      context: {},
    });
    await vi.advanceTimersByTimeAsync(ACTION_TIMEOUT_MS);
    await vi.advanceTimersByTimeAsync(ACTION_TIMEOUT_MS);

    const result = await pending;
    expect(ACTION_TIMEOUT_MS).toBe(30_000);
    expect(result).toEqual({
      kind: "network",
      message: "the server didn't answer within 30 seconds.",
    });
    const ids = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)).action_id);
    expect(ids).toHaveLength(2);
    expect(ids[1]).toBe(ids[0]);
  });

  it("times out a response whose body stalls after its headers, then retries", async () => {
    const stalled = () =>
      Promise.resolve(
        new Response(new ReadableStream({ start: () => {} }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    fetchMock.mockImplementationOnce(stalled).mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          action_id: "x",
          status: "accepted",
          delivery: "message",
          action_cursor: 1,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );

    const pending = submitAction("conv_1", "inst_1", {
      revision: 1,
      componentId: "submit",
      name: "submit",
      context: {},
    });
    await vi.advanceTimersByTimeAsync(ACTION_TIMEOUT_MS);

    await expect(pending).resolves.toEqual({ kind: "accepted" });
    const ids = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)).action_id);
    expect(ids).toHaveLength(2);
    expect(ids[1]).toBe(ids[0]);
  });

  it("tells a policy denial apart from a viewer without edit access", async () => {
    const answer = (code: string, message: string) =>
      new Response(JSON.stringify({ error: { code, message } }), {
        status: 403,
        headers: { "content-type": "application/json" },
      });
    const submit = () =>
      submitAction("conv_1", "inst_1", {
        revision: 1,
        componentId: "submit",
        name: "submit",
        context: {},
      });

    fetchMock.mockResolvedValueOnce(answer("POLICY_DENIED", "a policy blocked this submission"));
    await expect(submit()).resolves.toEqual({
      kind: "rejected",
      message: "a policy blocked this submission",
    });
    fetchMock.mockResolvedValueOnce(answer("FORBIDDEN", "read-only viewer"));
    await expect(submit()).resolves.toEqual({ kind: "forbidden" });
  });
});
