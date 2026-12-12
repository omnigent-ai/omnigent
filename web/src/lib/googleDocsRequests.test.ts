// Guards agent review requests: sent through normal chat delivery, and refused while the agent is busy.
import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { initChatStore, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { setOmnigentHostConfig } from "./host";
import { writeAlwaysSteer } from "./alwaysSteerPreferences";
import { setSessionHostResolver } from "./identity";
import { requestGoogleDocReview } from "./googleDocsRequests";

const URL = "https://docs.google.com/document/u/2/d/example/edit?usp=sharing#tab=t.one";
const fetcher = vi.fn<typeof fetch>();
let sessionId: string;
let sequence = 0;
let current: boolean;
let client: QueryClient;
const posts = () =>
  fetcher.mock.calls.filter(
    ([url, init]) => String(url).endsWith("/events") && init?.method === "POST",
  );
const request = (url = URL) => requestGoogleDocReview(sessionId, url, () => current);
beforeEach(() => {
  sessionId = `review_${++sequence}`;
  current = true;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  initChatStore(client);
  useChatStore.setState({
    conversationId: sessionId,
    boundAgentId: "agent",
    abortController: new AbortController(),
    blocks: [],
    pendingUserMessages: [],
    queuedMessages: [],
    status: "idle",
    sessionStatus: "idle",
    startupPending: false,
  });
  setOmnigentHostConfig({ serverIdentity: "backend-a", fetcher });
  setSessionHostResolver(null);
  fetcher
    .mockReset()
    .mockImplementation(async (_url, init) =>
      init?.method === "POST"
        ? Response.json({ queued: true, item_id: "review_input" })
        : Response.json({ id: sessionId, status: "idle", items: [], data: [], has_more: false }),
    );
  vi.stubGlobal("fetch", fetcher);
  writeAlwaysSteer(false);
});
afterEach(() => {
  useChatStore.getState().abortController?.abort();
  for (const entry of conversationRegistry.all()) entry.getState().abortController?.abort();
  conversationRegistry.clear();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("posts the canonical URL through normal chat delivery with native comments and read-only fallback", async () => {
  await request();
  expect(posts()).toHaveLength(1);
  const [url, init] = posts()[0];
  expect(url).toBe(`/v1/sessions/${sessionId}/events`);
  const event = JSON.parse(String(init?.body));
  expect(event.data.stable_id).toMatch(/^[a-f0-9]{32}$/);
  const text = event.data.content[0].text;
  expect(text).toContain("https://docs.google.com/document/d/example/edit?tab=t.one");
  expect(text).not.toContain("usp=");
  expect(text).not.toContain("/u/2/");
  expect(text).toContain("native comment threads where permitted");
  expect(text).toContain("read-only or commenting is unavailable");
  expect(text).toContain("findings and suggested changes in chat");
  expect(text).toContain("Report missing Google access in chat");
  expect(fetcher.mock.calls.every(([input]) => String(input).startsWith("/v1/"))).toBe(true);
});

it("rejects unsupported targets and unconnected sessions without posting", async () => {
  await expect(request(URL + "&heading=h.example")).rejects.toThrow("supported");
  useChatStore.setState({ boundAgentId: null });
  await expect(request()).rejects.toThrow("connect");
  expect(posts()).toEqual([]);
});

it.each([false, true])(
  "refuses while the agent is busy instead of queueing (always-steer=%s)",
  async (alwaysSteer) => {
    writeAlwaysSteer(alwaysSteer);
    useChatStore.setState({ status: "streaming", sessionStatus: "running" });
    await expect(request()).rejects.toThrow("busy");
    expect(posts()).toEqual([]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  },
);

it("does not post once the originating session is no longer current", async () => {
  current = false;
  await expect(request()).rejects.toThrow("session changed");
  expect(posts()).toEqual([]);
});

it("reports a policy denial to the caller", async () => {
  fetcher.mockImplementation(async () =>
    Response.json({ denied: true, reason: "Blocked by policy" }),
  );
  await expect(request()).rejects.toThrow("policy blocked");
});

it("pins review delivery to the originating live grid session", async () => {
  const id = sessionId + "_grid";
  conversationRegistry.acquire(id).setState({
    boundAgentId: "grid-agent",
    status: "idle",
    sessionStatus: "idle",
    startupPending: false,
    abortController: new AbortController(),
  });
  await requestGoogleDocReview(id, URL, () => true);
  expect(posts()).toHaveLength(1);
  expect(posts()[0][0]).toBe(`/v1/sessions/${id}/events`);
  expect(useChatStore.getState().conversationId).toBe(sessionId);
});
