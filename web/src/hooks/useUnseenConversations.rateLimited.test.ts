// A read-state mark the rate limiter refused can't overwrite a newer one when its retry goes out.
// The real sync and request layers run; only `fetch` is faked.

import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

const fetchMock = vi.fn();
/** The read-state PUTs sent, in order: which conversation, and whether it marked it unread. */
let puts: [conversation: string, unread: boolean][] = [];

/** Answer the read-state PUTs with *statuses* in turn (the last repeats); everything else with 200. */
function answerPuts(...statuses: number[]): void {
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method !== "PUT" || !url.endsWith("/read-state")) {
      return Promise.resolve(new Response("{}", { status: 200 }));
    }
    const conversation = decodeURIComponent(url.split("/")[3]!);
    puts.push([conversation, (JSON.parse(String(init.body)) as { unread: boolean }).unread]);
    const status = statuses.length > 1 ? statuses.shift()! : statuses[0]!;
    return Promise.resolve(
      status === 429
        ? new Response('{"error_code":"REQUEST_LIMIT_EXCEEDED"}', {
            status,
            headers: { "Retry-After": "1" },
          })
        : new Response(null, { status }),
    );
  });
}

function recordToasts(): string[] {
  const toasts: string[] = [];
  const onToast = (e: Event) =>
    toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
  window.addEventListener("omnigent:toast", onToast);
  onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
  return toasts;
}

beforeEach(() => {
  puts = [];
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  vi.resetModules();
  localStorage.clear();
  vi.useFakeTimers({ now: 10_000_000 });
  vi.spyOn(Math, "random").mockReturnValue(0.5);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("read-state marks under a rate limit", () => {
  it("drops a refused mark's retry once a newer mark of the same session gets through", async () => {
    answerPuts(429, 200);
    const toasts = recordToasts();
    const mod = await import("./useUnseenConversations");
    mod.seedReadState([]);

    // Refused; its retry is due 1.125 s later.
    mod.markConversationUnread("conv-1", 5_000);
    await vi.advanceTimersByTimeAsync(1_050);
    // The user changes their mind before the retry: marking it read goes through.
    mod.markConversationRead("conv-1", 5_000);
    await vi.runAllTimersAsync();

    // The refused "unread" is never sent again, so the server keeps "read".
    expect(puts).toEqual([
      ["conv-1", true],
      ["conv-1", false],
    ]);
    expect(toasts).toEqual([]);
  });

  it("leaves another session's refused mark to retry", async () => {
    answerPuts(429, 429, 200);
    const mod = await import("./useUnseenConversations");
    mod.seedReadState([]);

    mod.markConversationUnread("conv-1", 5_000);
    mod.markConversationUnread("conv-2", 5_000);
    await vi.advanceTimersByTimeAsync(1_050);
    mod.markConversationRead("conv-1", 5_000);
    await vi.runAllTimersAsync();

    expect(puts).toEqual([
      ["conv-1", true],
      ["conv-2", true],
      ["conv-1", false],
      ["conv-2", true],
    ]);
  });
});
