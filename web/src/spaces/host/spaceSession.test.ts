import { createElement, type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { useShowSpaceInSession } from "@/spaces/ui/spaceQueries";
import { setSpaceSession } from "@/spaces/api/spaceApi";
import { beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { resetSpaceComposerDock, useSpaceComposerDock } from "@/lib/spaceComposerDock";
import { landingDrafts } from "@/shell/landingDrafts";
import type { LandingDraft } from "@/shell/NewChatDialog";

import type * as IdentityModule from "@/lib/identity";
import type * as SessionsApiModule from "@/lib/sessionsApi";

import { BridgeError } from "./spaceBridge";
import {
  acknowledgeStartedSpaceInput,
  recordSpaceDeliveries,
  adoptStartedSpaceSession,
  forgetSpaceSessionStarts,
  knownSpaceSession,
  openSpaceAtKnownSession,
  spaceSessionStarting,
  setSpaceSessionStarting,
  onSessionSpacesChanged,
  onSpaceShownForActions,
  openSpaceFullScreen,
  openSpaceInSession,
  openSpaceSession,
  quoteInSpaceSession,
  requestSpaceAction,
  spaceSelectionQuote,
  mayHaveBeenDelivered,
} from "./spaceSession";

// The message posted to the session, the side panel and composer requests, and the requests to
// the space routes are the observables, so only those transports are replaced.
const sendUserMessage = vi.fn((_sessionId: string, _text: string) => Promise.resolve({}));
const queueSpaceComposerQuote = vi.fn(
  (_sessionId: string, _kind: string, _text: string, _destination?: string) => {},
);
const requestSpaceRailTab = vi.fn(
  (_sessionId: string, _key: string, _options?: { maximize?: boolean }) => {},
);
const exitSpaceRailFullScreen = vi.fn((_sessionId: string | null) => {});
const setSpaceNewSessionTabMaximized = vi.fn((_maximized: boolean) => {});
// Whether the space fills the screen; a test sets it.
let fillsScreen = false;
const requestSpaceCreateSessionMenu = vi.fn((_review?: unknown) => {});
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  sendUserMessage: (sessionId: string, text: string) => sendUserMessage(sessionId, text),
}));
vi.mock("@/lib/spaceComposerQuotes", () => ({
  queueSpaceComposerQuote: (...args: [string, string, string, string?]) =>
    queueSpaceComposerQuote(...args),
}));
vi.mock("@/lib/spaceRailTabs", () => ({
  SPACE_FULL_SCREEN_PARAM: "space",
  requestSpaceRailTab: (...args: [string, string, { maximize?: boolean }?]) =>
    requestSpaceRailTab(...args),
  exitSpaceRailFullScreen: (sessionId: string | null) => exitSpaceRailFullScreen(sessionId),
  setSpaceNewSessionTabMaximized: (maximized: boolean) => setSpaceNewSessionTabMaximized(maximized),
  spaceFillsScreen: () => fillsScreen,
  requestSpaceCreateSessionMenu: (review?: unknown) => requestSpaceCreateSessionMenu(review),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) =>
    fakeServer.fetch(input, init),
}));

// A small stand-in for a request-mocking server: handlers answer by method and path, and every
// request is recorded so a test can wait for it and read its body.
interface MockResult {
  status: number;
  body: unknown;
}
type Transform = (result: MockResult) => void;
type Handler = (
  req: unknown,
  res: (...transforms: Transform[]) => MockResult,
  ctx: MockContext,
) => MockResult | Promise<MockResult>;
interface MockContext {
  json: (body: unknown) => Transform;
  status: (status: number) => Transform;
}
const mockContext: MockContext = {
  json:
    (body: unknown): Transform =>
    (result) => {
      result.body = body;
    },
  status:
    (status: number): Transform =>
    (result) => {
      result.status = status;
    },
};
function respond(...transforms: Transform[]): MockResult {
  const result: MockResult = { status: 200, body: undefined };
  transforms.forEach((transform) => transform(result));
  return result;
}
interface Route {
  method: string;
  pattern: RegExp;
  handler: Handler;
}
function route(method: string) {
  return (path: string, handler: Handler): Route => ({
    method,
    pattern: new RegExp(`^${path.replace(/:[A-Za-z]+/g, "[^/?]+")}(\\?.*)?$`),
    handler,
  });
}
const rest = { get: route("GET"), post: route("POST"), put: route("PUT"), delete: route("DELETE") };
interface RecordedRequest {
  method: string;
  path: string;
  json: () => Promise<unknown>;
}
function createFakeServer() {
  let routes: Route[] = [];
  let requests: RecordedRequest[] = [];
  let waiters: { method: string; path: string; resolve: (request: RecordedRequest) => void }[] = [];
  return {
    reset() {
      routes = [];
      requests = [];
      waiters = [];
    },
    use(...added: Route[]) {
      routes = [...added, ...routes];
    },
    requests(method: string, path: string): RecordedRequest[] {
      return requests.filter((r) => r.method === method.toUpperCase() && r.path === path);
    },
    waitForRequest(method: string, path: string): Promise<RecordedRequest> {
      const found = requests.find((r) => r.method === method.toUpperCase() && r.path === path);
      if (found) return Promise.resolve(found);
      return new Promise((resolve) => {
        waiters.push({ method: method.toUpperCase(), path, resolve });
      });
    },
    async fetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
      const path = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      const text = typeof init?.body === "string" ? init.body : "";
      const request: RecordedRequest = {
        method,
        path,
        json: async () => (text ? JSON.parse(text) : undefined),
      };
      requests.push(request);
      waiters = waiters.filter((waiter) => {
        if (waiter.method === method && waiter.path === path) {
          waiter.resolve(request);
          return false;
        }
        return true;
      });
      const match = routes.find((r) => r.method === method && r.pattern.test(path));
      const result = match
        ? await match.handler(request, respond, mockContext)
        : { status: 404, body: {} };
      return new Response(result.body === undefined ? null : JSON.stringify(result.body), {
        status: result.status,
        headers: { "Content-Type": "application/json" },
      });
    },
  };
}
const fakeServer = createFakeServer();

function parse(path: string): URL {
  return new URL(path, "https://omnigent.example.com");
}

const API = "/v1/spaces";
const EDITOR = {
  id: "app-1",
  name: "Team board",
  permissions: { read: true, write_data: true, publish: true, manage: false },
};
const ENTRY = {
  id: "act1",
  version: "v1",
  value: { action: "run_card", params: { cardId: "c1" }, state: "queued" },
};

// message posted to the session and the page opened beside the space are the observables.
describe("space session", () => {
  const server = fakeServer;
  const waitForRequest = (method: string, path: string) => fakeServer.waitForRequest(method, path);
  const navigate = vi.fn((_url: string) => undefined);
  // Moves the page's URL the way the app's router does, for a test that checks where the viewer is.
  const navigateInBrowser = vi.fn((url: string) => window.history.pushState({}, "", url));

  beforeEach(() => {
    fakeServer.reset();
    sendUserMessage.mockClear();
    queueSpaceComposerQuote.mockClear();
    requestSpaceRailTab.mockClear();
    exitSpaceRailFullScreen.mockClear();
    setSpaceNewSessionTabMaximized.mockClear();
    requestSpaceCreateSessionMenu.mockClear();
    fillsScreen = false;
    forgetSpaceSessionStarts();
    resetSpaceComposerDock();
    navigate.mockClear();
    navigateInBrowser.mockClear();
    window.history.replaceState({}, "", "/");
  });

  it("asks again for nothing while the viewer's space session is being created", async () => {
    const queued = vi.fn();
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => {
        queued();
        return res(ctx.json({ id: "act1", delivered: false, merged: false }));
      }),
    );
    setSpaceSessionStarting("app-1", true);
    expect(spaceSessionStarting("app-1")).toBe(true);

    // The session being created carries the earlier requests; a new one now would ask for
    // another session.
    await expect(
      requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate),
    ).rejects.toMatchObject({ code: "UNAVAILABLE" });
    expect(queued).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(requestSpaceCreateSessionMenu).not.toHaveBeenCalled();

    setSpaceSessionStarting("app-1", false);
    expect(spaceSessionStarting("app-1")).toBe(false);
  });

  it("opens the space in full screen in the viewer's space session", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    const linked = waitForRequest("put", `${API}/app-1/sessions/s_1`);

    await openSpaceFullScreen(EDITOR, navigate);

    await linked;
    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1", {
      maximize: true,
    });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
    expect(setSpaceNewSessionTabMaximized).not.toHaveBeenCalled();
  });

  it("remembers the session a link opened the space beside, and opens it there at once the next time", async () => {
    let answerSession: (result: MockResult) => void = () => {};
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    expect(knownSpaceSession("app-1")).toBeNull();
    await openSpaceFullScreen(EDITOR, navigate);
    expect(knownSpaceSession("app-1")).toBe("s_1");
    navigate.mockClear();
    requestSpaceRailTab.mockClear();
    fakeServer.reset();
    server.use(
      rest.get(
        `${API}/app-1/session`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_1", version: "v" })));
          }),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );

    const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigate, {
      fullScreen: false,
    });

    // Opened before the server has answered anything.
    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1", {
      maximize: false,
    });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);

    // Still the space's session: it gets the usual link, and stays known once that is done.
    answerSession({ status: 200, body: undefined });
    await checked;
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(1);
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(knownSpaceSession("app-1")).toBe("s_1");
  });

  it("links nothing for a reopen whose answer comes after another session took the space's actions", async () => {
    let answerSession: () => void = () => {};
    let answerNewLink: () => void = () => {};
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    fakeServer.reset();
    server.use(
      // Read on the server while s_1 was still the space's session, and answered late.
      rest.get(
        `${API}/app-1/session`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_1", version: "v" })));
          }),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
      rest.put(
        `${API}/app-1/sessions/s_2`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerNewLink = () => resolve(res(ctx.json({ items: [] })));
          }),
      ),
    );
    const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigate);

    // The viewer starts another session from the space meanwhile, which takes its actions.
    // Its link is still on its way when the reopen's answer comes.
    const adopted = adoptStartedSpaceSession("app-1", "s_2");
    await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_2`);
    expect(knownSpaceSession("app-1")).toBeNull();
    answerSession();
    await checked;
    // The late answer sends no link that could land after the new session's and undo it.
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);

    answerNewLink();
    await adopted;
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_2`)).toHaveLength(1);
    expect(knownSpaceSession("app-1")).toBeNull();
  });

  it("does not relink a stale session while Home registers its router", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    expect(knownSpaceSession("app-1")).toBe("s_1");
    fakeServer.reset();
    let answerSession: () => void = () => {};
    let answerRegistration: () => void = () => {};
    server.use(
      rest.get(
        `${API}/app-1/session`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_1", version: "v" })));
          }),
      ),
      rest.put(
        `${API}/app-1/session`,
        (_req, res) =>
          new Promise<MockResult>((resolve) => {
            answerRegistration = () => resolve(res());
          }),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigate);
    const registration = setSpaceSession("app-1", "s_router");
    await waitForRequest("put", `${API}/app-1/session`);
    expect(knownSpaceSession("app-1")).toBeNull();
    answerSession();
    await checked;
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);
    answerRegistration();
    await registration;
  });

  it("ignores a stale reopen when Home re-registers the session already known", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_router", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_router`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    expect(knownSpaceSession("app-1")).toBe("s_router");
    fakeServer.reset();
    let answerSession: () => void = () => {};
    server.use(
      rest.get(
        `${API}/app-1/session`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_1", version: "v" })));
          }),
      ),
      rest.put(`${API}/app-1/session`, (_req, res) => res()),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    const checked = openSpaceAtKnownSession(EDITOR, "s_router", navigate);
    await setSpaceSession("app-1", "s_router");
    answerSession();
    await checked;
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);
    expect(knownSpaceSession("app-1")).toBe("s_router");
  });

  it("moves the viewer on to the space's current session when the one it knew is no longer the space's", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    await openSpaceFullScreen(EDITOR, navigateInBrowser);
    fakeServer.reset();
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_2", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    navigateInBrowser.mockClear();

    await openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);

    // Sent to the session it knew at once, then to the space's current one. Only that one is linked.
    expect(navigateInBrowser.mock.calls.map(([url]) => parse(url).pathname)).toEqual([
      "/c/s_1",
      "/c/s_2",
    ]);
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_2`)).toHaveLength(1);
    expect(knownSpaceSession("app-1")).toBe("s_2");
  });

  it("leaves the viewer where they went when they navigate away before the server answers", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigateInBrowser);
    fakeServer.reset();
    let answerSession: () => void = () => {};
    server.use(
      rest.get(
        `${API}/app-1/session`,
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_2", version: "v" })));
          }),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    navigateInBrowser.mockClear();

    const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);
    await waitForRequest("get", `${API}/app-1/session`);
    // The viewer goes on to another page before the server answers.
    window.history.pushState({}, "", "/c/s_3");
    answerSession();
    await checked;

    expect(navigateInBrowser).toHaveBeenCalledTimes(1);
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_2`)).toHaveLength(0);
    expect(knownSpaceSession("app-1")).toBeNull();
  });

  it.each([
    ["names another session", "s_2"],
    ["names the same session", "s_1"],
  ])(
    "changes nothing once the open is no longer wanted, when the server %s",
    async (_, sessionNow) => {
      server.use(
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: "s_1", version: "v" })),
        ),
        rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
      );
      await openSpaceFullScreen(EDITOR, navigateInBrowser);
      fakeServer.reset();
      let answerSession: () => void = () => {};
      server.use(
        rest.get(
          `${API}/app-1/session`,
          (_req, res, ctx) =>
            new Promise<MockResult>((resolve) => {
              answerSession = () =>
                resolve(res(ctx.json({ session_id: sessionNow, version: "v" })));
            }),
        ),
        rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
          res(ctx.json({ items: [] })),
        ),
      );
      navigateInBrowser.mockClear();
      requestSpaceRailTab.mockClear();

      let wanted = true;
      const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser, {
        wanted: () => wanted,
      });
      await waitForRequest("get", `${API}/app-1/session`);
      // A newer open takes over before the server answers.
      wanted = false;
      answerSession();
      await checked;

      // Only the move it made at once: no link, no tab and no move after the answer.
      expect(navigateInBrowser).toHaveBeenCalledTimes(1);
      expect(requestSpaceRailTab).toHaveBeenCalledTimes(1);
      expect(fakeServer.requests("put", `${API}/app-1/sessions/${sessionNow}`)).toHaveLength(0);
    },
  );

  it("does nothing at all for an open that is already unwanted when it starts", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigateInBrowser);
    fakeServer.reset();
    navigateInBrowser.mockClear();
    requestSpaceRailTab.mockClear();

    await openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser, { wanted: () => false });

    // No tab is picked that a later visit to the session could take up, and nothing is sent.
    expect(requestSpaceRailTab).not.toHaveBeenCalled();
    expect(navigateInBrowser).not.toHaveBeenCalled();
    expect(fakeServer.requests("get", `${API}/app-1/session`)).toHaveLength(0);
  });

  // Opens the space beside s_1 so the next open knows it, then serves `session` for the space's
  // session now and `link` for links to any session.
  async function knowS1Then(
    session: Handler,
    link: Handler = (_req, res, ctx) => res(ctx.json({ items: [] })),
  ) {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigateInBrowser);
    fakeServer.reset();
    navigateInBrowser.mockClear();
    setSpaceNewSessionTabMaximized.mockClear();
    server.use(
      rest.get(`${API}/app-1/session`, session),
      rest.put(`${API}/app-1/sessions/:sessionId`, link),
    );
  }

  it("leaves the viewer where they went when they navigate away while the current session is linked", async () => {
    let answerLink: () => void = () => {};
    await knowS1Then(
      (_req, res, ctx) => res(ctx.json({ session_id: "s_2", version: "v" })),
      (_req, res, ctx) =>
        new Promise<MockResult>((resolve) => {
          answerLink = () => resolve(res(ctx.json({ items: [] })));
        }),
    );

    const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);
    await waitForRequest("put", `${API}/app-1/sessions/s_2`);
    window.history.pushState({}, "", "/c/s_3");
    answerLink();
    await checked;

    // Only the fast path's move to s_1 was made, and s_2 is not remembered as opened.
    expect(navigateInBrowser).toHaveBeenCalledTimes(1);
    expect(parse(navigateInBrowser.mock.calls[0][0]).pathname).toBe("/c/s_1");
    expect(window.location.pathname).toBe("/c/s_3");
    expect(knownSpaceSession("app-1")).toBeNull();
    expect(fakeServer.requests("get", `${API}/app-1/session`)).toHaveLength(1);
  });

  // 404, 403 and 410 also cover a current session archived or deleted before it is linked.
  it.each([500, 404, 403, 410])(
    "leaves the viewer on the session they were sent to when linking the current one fails with %i",
    async (status) => {
      await knowS1Then(
        (_req, res, ctx) => res(ctx.json({ session_id: "s_2", version: "v" })),
        (_req, res, ctx) => res(ctx.status(status), ctx.json({})),
      );

      await openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);

      // The server is asked once, and a failure does not send the viewer to New session.
      expect(fakeServer.requests("get", `${API}/app-1/session`)).toHaveLength(1);
      expect(navigateInBrowser).toHaveBeenCalledTimes(1);
      expect(window.location.pathname).toBe("/c/s_1");
      expect(setSpaceNewSessionTabMaximized).not.toHaveBeenCalled();
      expect(knownSpaceSession("app-1")).toBeNull();
    },
  );

  it.each([
    ["shows another space full screen there", "other", false],
    ["shows this space full screen there", "app-1", true],
  ] as const)(
    "decides whether to move a viewer who %s before the server answers",
    async (_label, shown, moved) => {
      let answerSession: () => void = () => {};
      await knowS1Then(
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: "s_2", version: "v" })));
          }),
      );

      const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);
      await waitForRequest("get", `${API}/app-1/session`);
      // Showing a space full screen rewrites only the session page's query.
      window.history.replaceState({}, "", `/c/s_1?space=${shown}`);
      answerSession();
      await checked;

      expect(navigateInBrowser.mock.calls.map(([url]) => parse(url).pathname)).toEqual(
        moved ? ["/c/s_1", "/c/s_2"] : ["/c/s_1"],
      );
      expect(fakeServer.requests("put", `${API}/app-1/sessions/s_2`)).toHaveLength(moved ? 1 : 0);
      // A viewer left alone keeps the other space they chose full screen.
      expect(`${window.location.pathname}${window.location.search}`).toBe(
        moved ? "/c/s_2" : "/c/s_1?space=other",
      );
      expect(knownSpaceSession("app-1")).toBe(moved ? "s_2" : null);
    },
  );

  it.each([
    ["still there", false],
    ["gone elsewhere first", true],
  ] as const)(
    "opens New session for a viewer %s when the space has no session any more",
    async (_label, left) => {
      let answerSession: () => void = () => {};
      await knowS1Then(
        (_req, res, ctx) =>
          new Promise<MockResult>((resolve) => {
            answerSession = () => resolve(res(ctx.json({ session_id: null, version: "v" })));
          }),
      );

      const checked = openSpaceAtKnownSession(EDITOR, "s_1", navigateInBrowser);
      await waitForRequest("get", `${API}/app-1/session`);
      if (left) window.history.pushState({}, "", "/c/s_3");
      answerSession();
      await checked;

      expect(knownSpaceSession("app-1")).toBeNull();
      if (left) {
        expect(navigateInBrowser).toHaveBeenCalledTimes(1);
        expect(setSpaceNewSessionTabMaximized).not.toHaveBeenCalled();
        return;
      }
      expect(navigateInBrowser).toHaveBeenCalledTimes(2);
      const opened = parse(navigateInBrowser.mock.calls[1][0]);
      expect(opened.pathname).toBe("/");
      expect(opened.searchParams.get("space_start")).toBe("app-1");
      expect(setSpaceNewSessionTabMaximized).toHaveBeenCalledWith(true);
    },
  );

  it("forgets the session it knew and moves the viewer nowhere when the lookup fails", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    fakeServer.reset();
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) => res(ctx.status(500), ctx.json({}))),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );

    await openSpaceAtKnownSession(EDITOR, "s_1", navigate);

    // The next open looks the session up again.
    expect(knownSpaceSession("app-1")).toBeNull();
    // Neither the session it knew nor the one that is the space's now is linked.
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(0);
    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_2`)).toHaveLength(0);
    expect(navigate).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["sent while the open's own link is unanswered", "during"],
    ["still unanswered when the open begins", "before"],
  ] as const)(
    "does not remember the session of an open that crossed another session's link, %s",
    async (_label, when) => {
      const answers: Record<string, () => void> = {};
      const held = (sessionId: string) =>
        rest.put(
          `${API}/app-1/sessions/${sessionId}`,
          (_req, res, ctx) =>
            new Promise<MockResult>((resolve) => {
              answers[sessionId] = () => resolve(res(ctx.json({ items: [] })));
            }),
        );
      server.use(
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: "s_1", version: "v" })),
        ),
        held("s_1"),
        held("s_2"),
      );
      // Another session takes the space's actions, as one the viewer starts from the space does.
      const adopt = () => adoptStartedSpaceSession("app-1", "s_2");
      let adopted: Promise<unknown>;
      let opened: Promise<void>;
      if (when === "before") {
        adopted = adopt();
        await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_2`);
        opened = openSpaceFullScreen(EDITOR, navigate);
        await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_1`);
      } else {
        opened = openSpaceFullScreen(EDITOR, navigate);
        await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_1`);
        adopted = adopt();
        await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_2`);
      }

      answers.s_2();
      await adopted;
      answers.s_1();
      await opened;

      // Which link the server applied last is not known here: the next open asks.
      expect(knownSpaceSession("app-1")).toBeNull();
      expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
    },
  );

  it("forgets the session it knew, without moving the viewer again, when its link fails", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    fakeServer.reset();
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      // Still the space's session by the lookup, and gone by the time it is linked.
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.status(404), ctx.json({}))),
    );

    await openSpaceAtKnownSession(EDITOR, "s_1", navigate);

    expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(1);
    expect(knownSpaceSession("app-1")).toBeNull();
    expect(navigate).toHaveBeenCalledTimes(2);
  });

  it("forgets the session it knew when the side panel shows the space beside another to take its actions", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    const queryClient = new QueryClient();
    const { result } = renderHook(() => useShowSpaceInSession(), {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    });

    // Hiding it somewhere, or a show that takes no actions, leaves the space's session as it was.
    await act(() =>
      result.current.mutateAsync({ spaceId: "app-1", sessionId: "s_2", shown: false }),
    );
    await act(() =>
      result.current.mutateAsync({
        spaceId: "app-1",
        sessionId: "s_2",
        shown: true,
        handlesActions: false,
      }),
    );
    expect(knownSpaceSession("app-1")).toBe("s_1");

    // The panel's own show, as Try again does for an unfinished space: forgotten as it is sent.
    let shown: Promise<unknown> = Promise.resolve();
    act(() => {
      shown = result.current.mutateAsync({ spaceId: "app-1", sessionId: "s_2", shown: true });
    });
    await fakeServer.waitForRequest("put", `${API}/app-1/sessions/s_2`);
    expect(knownSpaceSession("app-1")).toBeNull();
    await act(async () => {
      await shown;
    });
  });

  it("forgets the session it knew once the space is shown beside another to take its actions", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    await openSpaceFullScreen(EDITOR, navigate);
    expect(knownSpaceSession("app-1")).toBe("s_1");

    // A session that only shows the space changes nothing; one that takes its actions may.
    await openSpaceInSession("app-1", "s_2", navigate, { handlesActions: false });
    expect(knownSpaceSession("app-1")).toBe("s_1");
    await openSpaceInSession("app-1", "s_2", navigate);
    expect(knownSpaceSession("app-1")).toBeNull();
  });

  it("tells when it shows a space beside a session to take its actions, and not for a plain show", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );
    const shown: [string, string][] = [];
    const stop = onSpaceShownForActions((spaceId, sessionId) => shown.push([spaceId, sessionId]));

    await openSpaceFullScreen(EDITOR, navigate);
    expect(shown).toEqual([["app-1", "s_1"]]);

    // A session that only shows the space doesn't take its actions: nothing changed.
    await openSpaceInSession("app-1", "s_1", navigate, { handlesActions: false });
    expect(shown).toHaveLength(1);
    stop();
  });

  it("opens the space docked when fullScreen is false, for both existing and new sessions", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_1`, (_req, res, ctx) => res(ctx.json({ items: [] }))),
    );

    await openSpaceFullScreen(EDITOR, navigate, { fullScreen: false });

    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1", {
      maximize: false,
    });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");

    navigate.mockClear();
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: "v" })),
      ),
    );
    await openSpaceFullScreen(EDITOR, navigate, { fullScreen: false });

    expect(setSpaceNewSessionTabMaximized).toHaveBeenCalledWith(false);
    const opened = parse(navigate.mock.calls[0][0]);
    expect(opened.pathname).toBe("/");
    expect(opened.searchParams.get("space_start")).toBe("app-1");
    expect(opened.searchParams.get("space")).toBeNull();
  });

  it("opens the space in full screen beside New session when the space session is gone", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_old", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/s_old`, (_req, res, ctx) =>
        res(ctx.status(404), ctx.json({})),
      ),
    );

    await openSpaceFullScreen(EDITOR, navigate);

    expect(requestSpaceRailTab).not.toHaveBeenCalled();
    expect(setSpaceNewSessionTabMaximized).toHaveBeenCalledWith(true);
    const opened = parse(navigate.mock.calls[0][0]);
    expect(opened.pathname).toBe("/");
    expect(opened.searchParams.get("space_start")).toBe("app-1");
    // The link itself names the space filling the screen, so a link with a prompt alone means
    // the composer should show.
    expect(opened.searchParams.get("space")).toBe("app-1");
    expect(opened.searchParams.get("prompt")).toContain(
      'This is my space session for "Team board"',
    );
  });

  it("opens New session without instructions for a viewer who cannot edit the space", async () => {
    const viewer = {
      ...EDITOR,
      permissions: { read: true, write_data: false, publish: false, manage: false },
    };

    await openSpaceFullScreen(viewer, navigate);

    const opened = parse(navigate.mock.calls[0][0]);
    expect(opened.searchParams.get("space_start")).toBe("app-1");
    expect(opened.searchParams.has("prompt")).toBe(false);
    expect(setSpaceNewSessionTabMaximized).toHaveBeenCalledWith(true);
  });

  it("leaves full screen when a quote goes to the composer of the session beside it", async () => {
    await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, "s_rail");

    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_rail", "reply", "Card A");
    expect(exitSpaceRailFullScreen).toHaveBeenCalledWith("s_rail");
  });

  it("keeps full screen and opens the session's composer next to the selection", async () => {
    fillsScreen = true;
    const rect = { x: 10, y: 20, width: 30, height: 12 };
    await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, "s_rail", rect);

    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_rail", "reply", "Card A");
    expect(exitSpaceRailFullScreen).not.toHaveBeenCalled();
    expect(useSpaceComposerDock.getState()).toMatchObject({
      sessionId: "s_rail",
      spaceId: "app-1",
      open: true,
      anchor: rect,
    });
  });

  it("leaves full screen for Ask in side chat, as before", async () => {
    fillsScreen = true;
    await quoteInSpaceSession(EDITOR, "side_chat", "Card A", navigate, "s_rail");
    expect(exitSpaceRailFullScreen).toHaveBeenCalledWith("s_rail");
    expect(useSpaceComposerDock.getState().open).toBe(false);
  });

  it("opens the composer only once the space is linked to its session", async () => {
    let link: () => void = () => undefined;
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(
        `${API}/app-1/sessions/:sessionId`,
        (_req, res, ctx) =>
          new Promise((resolve) => {
            link = () => resolve(res(ctx.json({ items: [] })));
          }),
      ),
    );
    const linkArrived = waitForRequest("put", `${API}/app-1/sessions/s_1`);
    const replied = quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, {
      x: 1,
      y: 2,
      width: 3,
      height: 4,
    });
    // The link request has arrived and is held.
    await linkArrived;
    expect(queueSpaceComposerQuote).toHaveBeenCalled();
    expect(useSpaceComposerDock.getState().open).toBe(false);
    expect(navigate).not.toHaveBeenCalled();

    link();
    await replied;
    expect(useSpaceComposerDock.getState()).toMatchObject({ sessionId: "s_1", open: true });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
  });

  it("leaves the composer closed when the space can't be linked to its session", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) => res(ctx.status(403))),
    );
    await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, {
      x: 1,
      y: 2,
      width: 3,
      height: 4,
    });

    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_1", "reply", "Card A");
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
    expect(requestSpaceRailTab).not.toHaveBeenCalled();
    expect(useSpaceComposerDock.getState()).toMatchObject({ sessionId: null, open: false });
  });

  it("opens the space full screen beside its session, with the composer by the selection", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    const rect = { x: 10, y: 20, width: 30, height: 12 };
    await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, rect);

    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_1", "reply", "Card A");
    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1", { maximize: true });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
    expect(useSpaceComposerDock.getState()).toMatchObject({
      sessionId: "s_1",
      spaceId: "app-1",
      open: true,
      anchor: rect,
    });
  });

  describe("a Reply on a page that shows the space outside a session", () => {
    const rect = { x: 10, y: 20, width: 30, height: 12 };
    const serveSession = (sessionId: string | null, linkStatus = 200) =>
      server.use(
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: sessionId, version: "v" })),
        ),
        rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
          linkStatus === 200 ? res(ctx.json({ items: [] })) : res(ctx.status(linkStatus)),
        ),
      );

    it.each([
      ["it links the space there", 200],
      ["the link fails", 403],
    ])(
      "stays on the page with the session's composer by the selection when %s",
      async (_, status) => {
        serveSession("s_1", status);
        await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, rect, {
          replyInPlace: true,
        });

        // For the composer this page opens, not the session page's.
        expect(queueSpaceComposerQuote).toHaveBeenCalledWith(
          "s_1",
          "reply",
          "Card A",
          "session_panel",
        );
        // The session shows the space too, as a Reply from the space's page leaves it.
        await waitFor(() =>
          expect(fakeServer.requests("put", `${API}/app-1/sessions/s_1`)).toHaveLength(1),
        );
        expect(navigate).not.toHaveBeenCalled();
        expect(requestSpaceRailTab).not.toHaveBeenCalled();
        expect(useSpaceComposerDock.getState()).toMatchObject({
          sessionId: "s_1",
          spaceId: "app-1",
          open: true,
          anchor: rect,
        });
      },
    );

    it("opens the composer without waiting on the link, and nothing once the page has gone", async () => {
      let answerLink: () => void = () => {};
      let answerLookup: () => void = () => {};
      server.use(
        rest.get(
          `${API}/app-1/session`,
          (_req, res, ctx) =>
            new Promise<MockResult>((resolve) => {
              answerLookup = () => resolve(res(ctx.json({ session_id: "s_1", version: "v" })));
            }),
        ),
        rest.put(
          `${API}/app-1/sessions/:sessionId`,
          (_req, res, ctx) =>
            new Promise<MockResult>((resolve) => {
              answerLink = () => resolve(res(ctx.json({ items: [] })));
            }),
        ),
      );
      let shown = true;
      const replied = quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, rect, {
        replyInPlace: true,
        wanted: () => shown,
      });
      await fakeServer.waitForRequest("get", `${API}/app-1/session`);
      answerLookup();
      await replied;
      // Open while its link is still on the way.
      expect(useSpaceComposerDock.getState().open).toBe(true);
      answerLink();

      // A second Reply whose page goes while the space's session is looked up opens nothing.
      act(() => resetSpaceComposerDock());
      queueSpaceComposerQuote.mockClear();
      const late = quoteInSpaceSession(EDITOR, "reply", "Card B", navigate, undefined, rect, {
        replyInPlace: true,
        wanted: () => shown,
      });
      await waitFor(() =>
        expect(fakeServer.requests("get", `${API}/app-1/session`)).toHaveLength(2),
      );
      shown = false;
      answerLookup();
      await late;
      expect(useSpaceComposerDock.getState().open).toBe(false);
      expect(queueSpaceComposerQuote).not.toHaveBeenCalled();
    });

    it("still opens the session for Ask in side chat", async () => {
      serveSession("s_1");
      await quoteInSpaceSession(EDITOR, "side_chat", "Card A", navigate, undefined, rect, {
        replyInPlace: true,
      });
      expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
      expect(useSpaceComposerDock.getState().open).toBe(false);
    });

    it("still opens New session for a space with no session", async () => {
      serveSession(null);
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate, undefined, rect, {
        replyInPlace: true,
      });
      const opened = parse(navigate.mock.calls[0][0]);
      expect(opened.searchParams.get("space_start")).toBe("app-1");
      expect(opened.searchParams.get("prompt")).toContain("> Card A");
      expect(useSpaceComposerDock.getState().open).toBe(false);
    });
  });

  it("queues the action and posts it to the viewer's space session, without opening the pane", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    const queued = waitForRequest("post", `${API}/app-1/actions`);
    const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
    );

    expect(await (await queued).json()).toMatchObject({
      action: "run_card",
      params: { cardId: "c1" },
      operation_id: expect.any(String),
    });
    expect(receipt).toEqual({ actionId: "act1", delivery: "sent" });
    expect(sendUserMessage).toHaveBeenCalledWith(
      "s_1",
      'Space action\n{"action_id":"act1","action":"run_card","params":{"cardId":"c1"}}',
    );
    // The session works without the viewer leaving the space.
    expect(navigate).not.toHaveBeenCalled();
    // Recording the delivery lets Omnigent follow the action through the sessions doing it.
    expect(await (await delivered).json()).toEqual({ session_id: "s_1" });
  });

  it("joins a request that is still open in a session instead of sending it again", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
        res(ctx.json({ ...ENTRY, merged: true, delivered: true })),
      ),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
    );

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
    );

    expect(receipt).toEqual({ actionId: "act1", delivery: "merged" });
    expect(sendUserMessage).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("sends a merged request again when the open one never reached a session", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
        res(ctx.json({ ...ENTRY, merged: true })),
      ),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
    );

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
    );

    expect(receipt).toEqual({ actionId: "act1", delivery: "starting" });
    // New session opens again with the action, so starting it delivers the open entry. The link
    // leaves a full screen space docked so the composer shows.
    const link = parse(navigate.mock.calls[0][0]);
    expect(link.searchParams.has("space")).toBe(false);
    const prompt = link.searchParams.get("prompt") ?? "";
    expect(
      prompt.endsWith(
        'Space action\n{"action_id":"act1","action":"run_card","params":{"cardId":"c1"}}',
      ),
    ).toBe(true);
  });

  it("refuses an action a policy in the space session denies, and records no delivery", async () => {
    let deliveries = 0;
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) => {
        deliveries += 1;
        return res(ctx.json({ items: [] }));
      }),
    );
    // The events route answers a refused message like an accepted one, with `denied` set.
    sendUserMessage.mockResolvedValueOnce({ queued: false, denied: true });

    const request = requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
    );

    await expect(request).rejects.toMatchObject({ code: "PERMISSION_DENIED" });
    expect(deliveries).toBe(0);
  });

  it("reports Address all's message refused by a policy, so its comments stay open", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
    );
    sendUserMessage.mockResolvedValueOnce({ queued: false, denied: true });
    const onDelivered = vi.fn();

    await expect(
      openSpaceSession(EDITOR, "Address these comments", navigate, {
        deliver: true,
        reveal: false,
        onDelivered,
      }),
    ).rejects.toMatchObject({ code: "PERMISSION_DENIED" });
    expect(onDelivered).not.toHaveBeenCalled();
  });

  it.each([
    ["a 4xx answer", Object.assign(new Error("Bad request"), { status: 400 }), false],
    ["no answer", new TypeError("Failed to fetch"), true],
    ["a 5xx answer", Object.assign(new Error("Bad gateway"), { status: 502 }), true],
  ])(
    "says whether a message that failed with %s may still have reached the session",
    async (_label, failure, maybe) => {
      server.use(
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: "s_1", version: "v" })),
        ),
      );
      sendUserMessage.mockRejectedValueOnce(failure);

      const error = await openSpaceSession(EDITOR, "Build it", navigate, {
        deliver: true,
        reveal: false,
      }).catch((caught: unknown) => caught);

      expect(mayHaveBeenDelivered(error)).toBe(maybe);
    },
  );

  it("asks with the caller's key, and sends nothing for a request cancelled before its message left", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
    );
    const queued = waitForRequest("post", `${API}/app-1/actions`);
    const controller = new AbortController();
    controller.abort();

    const request = requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" }, operationId: "req-1" },
      navigate,
      undefined,
      controller.signal,
    );

    await expect(request).rejects.toMatchObject({ code: "CANCELLED" });
    expect(await (await queued).json()).toMatchObject({ operation_id: "req-1" });
    expect(sendUserMessage).not.toHaveBeenCalled();
  });

  it.each([
    ["an existing space session", "s_1"],
    ["no space session", null],
  ])(
    "sends, queues and opens nothing when cancelled while it looks up %s",
    async (_label, sessionId) => {
      let answer: () => void = () => {};
      const answered = new Promise<void>((resolve) => {
        answer = resolve;
      });
      server.use(
        rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
          res(ctx.status(201), ctx.json(ENTRY)),
        ),
        rest.get(`${API}/app-1/session`, async (_req, res, ctx) => {
          await answered;
          return res(ctx.json({ session_id: sessionId, version: "v" }));
        }),
      );
      const lookup = waitForRequest("get", `${API}/app-1/session`);
      const controller = new AbortController();

      const request = requestSpaceAction(
        EDITOR,
        { action: "run_card", params: { cardId: "c1" }, operationId: "req-1" },
        navigate,
        undefined,
        controller.signal,
      );
      await lookup;
      controller.abort();
      answer();

      await expect(request).rejects.toMatchObject({ code: "CANCELLED" });
      expect(sendUserMessage).not.toHaveBeenCalled();
      expect(navigate).not.toHaveBeenCalled();
      expect(fakeServer.requests("post", `${API}/app-1/actions/act1/delivery`)).toHaveLength(0);
    },
  );

  it("still takes a message the session answers without queueing it", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
    );
    sendUserMessage.mockResolvedValueOnce({ queued: false });

    expect(
      await openSpaceSession(EDITOR, "Address these comments", navigate, {
        deliver: true,
        reveal: false,
      }),
    ).toBe("sent");
  });

  it("records a delivery it couldn't record later, without sending the request again", async () => {
    let recordFails = true;
    let deliveries = 0;
    let merged = false;
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
        merged
          ? res(ctx.json({ ...ENTRY, merged: true, delivered: false }))
          : res(ctx.status(201), ctx.json(ENTRY)),
      ),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) => {
        deliveries += 1;
        return recordFails
          ? res(ctx.status(503), ctx.json({ error: { message: "busy" } }))
          : res(ctx.json({ items: [] }));
      }),
    );
    const request = { action: "run_card", params: { cardId: "c1" } };

    // The session gets the message; every try to record that fails.
    expect(await requestSpaceAction(EDITOR, request, navigate)).toEqual({
      actionId: "act1",
      delivery: "sent",
    });
    expect(deliveries).toBe(3);

    // The same request again joins the open entry, which the server still shows undelivered.
    merged = true;
    recordFails = false;
    expect(await requestSpaceAction(EDITOR, request, navigate)).toEqual({
      actionId: "act1",
      delivery: "merged",
    });
    expect(sendUserMessage).toHaveBeenCalledTimes(1);
    expect(deliveries).toBe(4);
    expect(navigate).not.toHaveBeenCalled();
  }, 10_000);

  it("starts the space session when the viewer has none, and shows the space beside it once started", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
    );

    expect(receipt).toEqual({ actionId: "act1", delivery: "starting" });
    expect(sendUserMessage).not.toHaveBeenCalled();
    const opened = parse(navigate.mock.calls[0][0]);
    expect(opened.pathname).toBe("/");
    expect(opened.searchParams.get("space_start")).toBe("app-1");
    const prompt = opened.searchParams.get("prompt") ?? "";
    expect(prompt.startsWith("Load the space skill and follow it.")).toBe(true);
    expect(prompt).toContain('This is my space session for "Team board" (space_id app-1):');
    // A short note: the session reads how to coordinate from the space skill.
    expect(prompt).toContain("sys_space_* tools");
    expect(prompt.split("\n\n")[0].length).toBeLessThan(400);
    expect(
      prompt.endsWith(
        'Space action\n{"action_id":"act1","action":"run_card","params":{"cardId":"c1"}}',
      ),
    ).toBe(true);

    expect(await adoptStartedSpaceSession("app-1", "temp:123")).toBe(false);
    const linked = waitForRequest("put", `${API}/app-1/sessions/s_new`);
    const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);
    expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
    await acknowledgeStartedSpaceInput("app-1", "s_new", prompt);
    // Shown beside the started session, which also makes it the viewer's space session.
    expect(await (await linked).json()).toEqual({ linked: true });
    // The action rode in the started session's first message, so it was delivered there.
    expect(await (await delivered).json()).toEqual({ session_id: "s_new" });
  });

  // Space full screen contract: an action from a space filling the screen keeps it filling the
  // screen. These pin intended behavior; change them only on purpose.
  describe("space full screen contract", () => {
    beforeEach(() => {
      fillsScreen = true;
    });

    it.each([
      ["the viewer's space session", undefined],
      ["the session the space is shown beside", "s_rail"],
    ])(
      "sends an action to %s without leaving full screen or opening anything",
      async (_case, railSessionId) => {
        // A session the space is shown beside and linked to is the viewer's space session.
        const sessionId = railSessionId ?? "s_1";
        server.use(
          rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
            res(ctx.status(201), ctx.json(ENTRY)),
          ),
          rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
            res(ctx.json({ session_id: sessionId, version: "v" })),
          ),
          rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
            res(ctx.json({ items: [] })),
          ),
        );
        const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);

        const receipt = await requestSpaceAction(
          EDITOR,
          { action: "run_card", params: { cardId: "c1" } },
          navigate,
          railSessionId,
        );

        expect(receipt).toEqual({ actionId: "act1", delivery: "sent" });
        expect(sendUserMessage).toHaveBeenCalledWith(
          sessionId,
          expect.stringContaining("Space action"),
        );
        expect(await (await delivered).json()).toEqual({ session_id: sessionId });
        expect(navigate).not.toHaveBeenCalled();
        expect(exitSpaceRailFullScreen).not.toHaveBeenCalled();
        expect(requestSpaceCreateSessionMenu).not.toHaveBeenCalled();
      },
    );

    it("with no session yet, keeps it full screen, asks for the Create session menu, and delivers the action in the session created", async () => {
      server.use(
        rest.post(`${API}/app-1/actions`, (_req, res, ctx) =>
          res(ctx.status(201), ctx.json(ENTRY)),
        ),
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: null, version: null })),
        ),
        rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
          res(ctx.json({ items: [] })),
        ),
        rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
          res(ctx.json({ items: [] })),
        ),
      );

      await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);

      // New session, with the space still full screen and the action as its first message.
      const opened = parse(navigate.mock.calls[0][0]);
      expect(opened.searchParams.get("space")).toBe("app-1");
      expect(opened.searchParams.get("space_start")).toBe("app-1");
      expect(opened.searchParams.get("prompt")).toContain('"action_id":"act1"');
      expect(sendUserMessage).not.toHaveBeenCalled();
      expect(requestSpaceCreateSessionMenu).toHaveBeenCalledTimes(1);
      expect(exitSpaceRailFullScreen).not.toHaveBeenCalled();

      // Create session: the session that starts is linked to the space and gets the action.
      const linked = waitForRequest("put", `${API}/app-1/sessions/s_new`);
      const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);
      const firstMessage = opened.searchParams.get("prompt");
      expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
      await acknowledgeStartedSpaceInput("app-1", "s_new", firstMessage);
      expect(await (await linked).json()).toEqual({ linked: true });
      expect(await (await delivered).json()).toEqual({ session_id: "s_new" });
      expect(exitSpaceRailFullScreen).not.toHaveBeenCalled();
    });
  });

  it("starts one session for several requests made before it exists", async () => {
    const second = { ...ENTRY, id: "act2", value: { ...ENTRY.value, params: { cardId: "c2" } } };
    let next = ENTRY;
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(next))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
      rest.post(`${API}/app-1/actions/:actionId/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );

    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    next = second;
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c2" } }, navigate);

    // The second link carries both requests, so the one session started handles both.
    const prompt = parse(navigate.mock.calls[1][0]).searchParams.get("prompt") ?? "";
    expect(prompt).toContain('"action_id":"act1"');
    expect(prompt).toContain('"action_id":"act2"');
    expect(prompt.match(/Load the space skill/g)).toHaveLength(1);
    const first = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);
    const other = waitForRequest("post", `${API}/app-1/actions/act2/delivery`);
    expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
    await acknowledgeStartedSpaceInput("app-1", "s_new", prompt);
    expect(await (await first).json()).toEqual({ session_id: "s_new" });
    expect(await (await other).json()).toEqual({ session_id: "s_new" });
  });

  it("links the started session without counting its requests delivered until its first message is accepted", async () => {
    const deliveries: string[] = [];
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
      rest.post(`${API}/app-1/actions/:actionId/delivery`, (req, res, ctx) => {
        deliveries.push((req as { path: string }).path.split("/actions/")[1].split("/")[0]);
        return res(ctx.json({ items: [] }));
      }),
    );
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    const prompt = parse(navigate.mock.calls[0][0]).searchParams.get("prompt") ?? "";
    const linked = waitForRequest("put", `${API}/app-1/sessions/s_new`);
    expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
    await linked;
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(deliveries).toEqual([]);
    await acknowledgeStartedSpaceInput("app-1", "s_new", prompt);
    await waitFor(() => expect(deliveries).toEqual(["act1"]));
  });

  it("acknowledges only the requests the session's first message carried", async () => {
    const second = { ...ENTRY, id: "act2", value: { ...ENTRY.value, params: { cardId: "c2" } } };
    let next = ENTRY;
    const deliveries: string[] = [];
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(next))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
      rest.post(`${API}/app-1/actions/:actionId/delivery`, (req, res, ctx) => {
        deliveries.push((req as { path: string }).path.split("/actions/")[1].split("/")[0]);
        return res(ctx.json({ items: [] }));
      }),
    );
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    next = second;
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c2" } }, navigate);
    const prompt = parse(navigate.mock.calls[1][0]).searchParams.get("prompt") ?? "";

    // The viewer deleted the second request from New session's prompt before sending it.
    const edited = prompt.slice(0, prompt.indexOf('Space action\n{"action_id":"act2"'));
    const linked = waitForRequest("put", `${API}/app-1/sessions/s_new`);
    expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
    await acknowledgeStartedSpaceInput("app-1", "s_new", edited);
    await linked;
    await waitFor(() => expect(deliveries).toEqual(["act1"]));

    // A session created without a known first message acknowledges nothing.
    deliveries.length = 0;
    next = ENTRY;
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    expect(await adoptStartedSpaceSession("app-1", "s_other")).toBe(true);
    await acknowledgeStartedSpaceInput("app-1", "s_other", null);
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(deliveries).toEqual([]);
  });

  it("counts nothing delivered when the accepted first message is a different one, and keeps the requests queued", async () => {
    const deliveries: string[] = [];
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
      rest.post(`${API}/app-1/actions/:actionId/delivery`, (req, res, ctx) => {
        deliveries.push((req as { path: string }).path.split("/actions/")[1].split("/")[0]);
        return res(ctx.json({ items: [] }));
      }),
    );
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    expect(await adoptStartedSpaceSession("app-1", "s_new")).toBe(true);
    // Its first send failed; the viewer took the request out and sent something else.
    expect(await acknowledgeStartedSpaceInput("app-1", "s_new", "Just say hi")).toEqual([]);
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(deliveries).toEqual([]);
    // Still queued: the next session started for the space carries it.
    navigate.mockClear();
    await requestSpaceAction(EDITOR, { action: "run_card", params: { cardId: "c1" } }, navigate);
    const prompt = parse(navigate.mock.calls[0][0]).searchParams.get("prompt") ?? "";
    expect(prompt).toContain('"action_id":"act1"');
  });

  it("returns the deliveries it couldn't record, after trying each again", async () => {
    let tries = 0;
    server.use(
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) => {
        tries += 1;
        return res(ctx.status(503), ctx.json({ error: { message: "busy" } }));
      }),
      rest.post(`${API}/app-1/actions/act2/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    expect(await recordSpaceDeliveries("app-1", "s_new", ["act1", "act2"])).toEqual(["act1"]);
    expect(tries).toBe(3);
  }, 10_000);

  it("sends actions and quotes to the session the space is shown beside", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      // The session beside the space is the viewer's space session.
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_rail", version: "v" })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
      "s_rail",
    );
    await quoteInSpaceSession(EDITOR, "reply", "Fix login", navigate, "s_rail");

    expect(receipt).toEqual({ actionId: "act1", delivery: "sent" });
    expect(sendUserMessage).toHaveBeenCalledWith("s_rail", expect.stringContaining("Space action"));
    expect(await (await delivered).json()).toEqual({ session_id: "s_rail" });
    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_rail", "reply", "Fix login");
    // The session is already on screen beside the space.
    expect(navigate).not.toHaveBeenCalled();
  });

  it("sends an action from beside a cited session to the viewer's space session", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_actions", version: "v" })),
      ),
      rest.post(`${API}/app-1/actions/act1/delivery`, (_req, res, ctx) =>
        res(ctx.json({ items: [] })),
      ),
    );
    const delivered = waitForRequest("post", `${API}/app-1/actions/act1/delivery`);

    // The space is shown beside s_cited, which its page cited; s_actions handles its actions.
    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
      "s_cited",
    );

    expect(receipt).toEqual({ actionId: "act1", delivery: "sent" });
    expect(sendUserMessage).toHaveBeenCalledTimes(1);
    expect(sendUserMessage).toHaveBeenCalledWith(
      "s_actions",
      expect.stringContaining("Space action"),
    );
    expect(await (await delivered).json()).toEqual({ session_id: "s_actions" });
    // The viewer stays on the session they are reading.
    expect(navigate).not.toHaveBeenCalled();
  });

  it("starts a space session instead of sending to a cited session when there is none", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) => res(ctx.json({ session_id: null }))),
    );

    const receipt = await requestSpaceAction(
      EDITOR,
      { action: "run_card", params: { cardId: "c1" } },
      navigate,
      "s_cited",
    );

    expect(receipt).toMatchObject({ delivery: "starting" });
    expect(sendUserMessage).not.toHaveBeenCalled();
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/");
  });

  it("sends nothing when the space session can't be looked up beside a cited session", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.status(503), ctx.json({ error: { code: "unavailable", message: "Try later" } })),
      ),
    );

    await expect(
      requestSpaceAction(
        EDITOR,
        { action: "run_card", params: { cardId: "c1" } },
        navigate,
        "s_cited",
      ),
    ).rejects.toMatchObject({ code: "UNAVAILABLE" });
    expect(sendUserMessage).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("starts a new space session when the remembered one is gone", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_gone", version: "v" })),
      ),
    );
    sendUserMessage.mockRejectedValueOnce(
      Object.assign(new Error("Session not found"), { status: 404 }),
    );

    const receipt = await requestSpaceAction(EDITOR, { action: "run_card", params: {} }, navigate);

    expect(receipt).toMatchObject({ delivery: "starting" });
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/");
  });

  it("reports a space session that could not take the request, keeping the viewer's place", async () => {
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => res(ctx.status(201), ctx.json(ENTRY))),
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
    );
    sendUserMessage.mockRejectedValueOnce(
      Object.assign(new Error("Host offline"), { status: 503 }),
    );

    await expect(
      requestSpaceAction(EDITOR, { action: "run_card", params: {} }, navigate),
    ).rejects.toMatchObject({ code: "UNAVAILABLE" });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("quotes a selection in the space session composer, like Reply in a session", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: "s_1", version: "v" })),
      ),
    );
    const quote = spaceSelectionQuote(EDITOR, {
      text: "Fix login",
      rect: { x: 0, y: 0, width: 0, height: 0 },
      occurrence: 2,
      ref: "cards/c1#title",
      label: "Card",
    });

    await quoteInSpaceSession(EDITOR, "side_chat", quote, navigate);

    expect(quote).toBe(
      'Fix login\n— Card in "Team board" (space_id app-1, ref cards/c1#title, occurrence 2)',
    );
    expect(queueSpaceComposerQuote).toHaveBeenCalledWith("s_1", "side_chat", quote);
    // The space session opens with the space in its side panel.
    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1");
    expect(parse(navigate.mock.calls[0][0]).pathname).toBe("/c/s_1");
  });

  it("starts the space session with the quote when the viewer has none", async () => {
    server.use(
      rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
        res(ctx.json({ session_id: null, version: null })),
      ),
    );

    await quoteInSpaceSession(
      EDITOR,
      "reply",
      'Fix login\n— "Team board" (space_id app-1)',
      navigate,
    );

    expect(queueSpaceComposerQuote).not.toHaveBeenCalled();
    const opened = parse(navigate.mock.calls[0][0]);
    expect(opened.pathname).toBe("/");
    expect(opened.searchParams.get("prompt")).toContain(
      '> Fix login\n> — "Team board" (space_id app-1)',
    );
  });

  describe("with no space session, while the space fills the screen", () => {
    // New session parks the draft a link gave it, edits included, with the link's space.
    const parkNewSessionDraft = (message: string, spaceId?: string) => {
      landingDrafts.set(null, { draft: { message, spaceId } as LandingDraft, revision: 1 });
    };
    const startMessageOf = (url: string) => parse(url).searchParams.get("prompt") ?? "";

    beforeEach(() => {
      landingDrafts.clear();
      fillsScreen = true;
      server.use(
        rest.get(`${API}/app-1/session`, (_req, res, ctx) =>
          res(ctx.json({ session_id: null, version: null })),
        ),
      );
    });

    it("keeps full screen and shows the first Reply's message in the Create session menu", async () => {
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);

      const opened = parse(navigate.mock.calls[0][0]);
      expect(opened.searchParams.get("space")).toBe("app-1");
      expect(opened.searchParams.get("prompt_append")).toBeNull();
      const prompt = opened.searchParams.get("prompt") ?? "";
      expect(prompt).toContain("> Card A");
      expect(requestSpaceCreateSessionMenu).toHaveBeenLastCalledWith({
        prompt,
        spaceId: "app-1",
        spaceName: EDITOR.name,
        fromSelection: true,
      });
      expect(exitSpaceRailFullScreen).not.toHaveBeenCalled();
    });

    it("adds a later Reply after New session's own text, so a quote the viewer removed stays removed", async () => {
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);
      parkNewSessionDraft("My own note", "app-1");
      // Long after the first Reply: New session still holds the draft, so it is still added to.
      const later = Date.now() + 2 * 60 * 60 * 1000;
      vi.spyOn(Date, "now").mockReturnValue(later);
      onTestFinished(() => {
        vi.restoreAllMocks();
      });
      await quoteInSpaceSession(EDITOR, "reply", "Card B", navigate);

      const opened = parse(navigate.mock.calls[1][0]);
      expect(opened.searchParams.get("space")).toBe("app-1");
      // Only the new quote is added to the message New session holds.
      expect(opened.searchParams.get("prompt_append")).toBe("> Card B\n\n");
      // A fresh composer would get the start message with just this quote.
      expect(opened.searchParams.get("prompt")).toContain("> Card B");
      expect(opened.searchParams.get("prompt")).not.toContain("Card A");
      // The menu then shows the whole draft, not a message Omnigent wrote.
      expect(requestSpaceCreateSessionMenu).toHaveBeenLastCalledWith(null);
    });

    it("adds a quote again when Reply is chosen on it again, as each Reply adds its quote", async () => {
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);
      parkNewSessionDraft(startMessageOf(navigate.mock.calls[0][0]), "app-1");
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);

      expect(parse(navigate.mock.calls[1][0]).searchParams.get("prompt_append")).toBe(
        "> Card A\n\n",
      );
    });

    it("adds Ask in side chat's quote after the earlier Reply when it leaves full screen", async () => {
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);
      parkNewSessionDraft(startMessageOf(navigate.mock.calls[0][0]), "app-1");
      await quoteInSpaceSession(EDITOR, "side_chat", "Card B", navigate);

      const opened = parse(navigate.mock.calls[1][0]);
      expect(opened.searchParams.get("space")).toBeNull();
      expect(opened.searchParams.get("prompt_append")).toBe("> Card B\n\n");
      expect(requestSpaceCreateSessionMenu).toHaveBeenCalledOnce();
    });

    it("adds a quote after an action requested before it", async () => {
      await openSpaceSession(EDITOR, "Space action\n{}", navigate, { deliver: true });
      parkNewSessionDraft(startMessageOf(navigate.mock.calls[0][0]), "app-1");
      await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);

      expect(parse(navigate.mock.calls[1][0]).searchParams.get("prompt_append")).toBe(
        "> Card A\n\n",
      );
    });

    it.each([
      ["a link from elsewhere", undefined],
      ["another space", "app-2"],
    ])(
      "replaces a New session draft from %s, rather than adding to it",
      async (_label, spaceId) => {
        parkNewSessionDraft("Unrelated text", spaceId);
        await quoteInSpaceSession(EDITOR, "reply", "Card A", navigate);

        const opened = parse(navigate.mock.calls[0][0]);
        expect(opened.searchParams.get("prompt_append")).toBeNull();
        expect(opened.searchParams.get("prompt")).toContain("> Card A");
        expect(requestSpaceCreateSessionMenu).toHaveBeenLastCalledWith(
          expect.objectContaining({ spaceId: "app-1" }),
        );
      },
    );
  });

  it("links the space to the session it opens, so its side panel shows the space", async () => {
    const linkedApps = [
      {
        ...EDITOR,
        owner_id: "owner@example.com",
        viewer_id: "viewer@example.com",
        published_revision: null,
        version: null,
      },
    ];
    server.use(
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) =>
        res(ctx.json({ items: linkedApps })),
      ),
    );
    const linked = waitForRequest("put", `${API}/app-1/sessions/s_1`);
    const changed = vi.fn();
    const unsubscribe = onSessionSpacesChanged(changed);

    await openSpaceInSession("app-1", "s_1", navigate);

    expect(await (await linked).json()).toEqual({ linked: true });
    expect(changed).toHaveBeenCalledWith("s_1", [expect.objectContaining({ id: "app-1" })]);
    expect(requestSpaceRailTab).toHaveBeenCalledWith("s_1", "space:app-1");
    expect(navigate).toHaveBeenCalledWith("/c/s_1");
    unsubscribe();
  });

  it("still opens the session when the space cannot be linked there", async () => {
    server.use(
      rest.put(`${API}/app-1/sessions/:sessionId`, (_req, res, ctx) => res(ctx.status(403))),
    );

    await openSpaceInSession("app-1", "s_1", navigate);

    expect(navigate).toHaveBeenCalledWith("/c/s_1");
  });

  it("refuses a viewer who cannot edit the space", async () => {
    const actions = vi.fn();
    server.use(
      rest.post(`${API}/app-1/actions`, (_req, res, ctx) => {
        actions();
        return res(ctx.status(201), ctx.json(ENTRY));
      }),
    );

    await expect(
      requestSpaceAction(
        { ...EDITOR, permissions: { ...EDITOR.permissions, publish: false } },
        { action: "run_card", params: {} },
        navigate,
      ),
    ).rejects.toEqual(
      new BridgeError(
        "PERMISSION_DENIED",
        "Running actions on this space needs Can edit space access.",
      ),
    );
    expect(actions).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });
});
