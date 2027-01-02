import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  SPACE_CONTENT_SECURITY_POLICY,
  SpaceFrame,
  buildSpaceFrameDocument,
  buildSpaceHostDocument,
  currentSpaceTheme,
  selectionPopupPosition,
  watchSpaceTheme,
} from "./SpaceFrame";
import {
  forgetSpaceConsentEverywhere,
  isSpaceConsentRemembered,
  rememberSpaceConsent,
} from "./spaceConsentStore";
import type { Space, SpaceContent } from "../api/spaceApi";
import {
  SPACE_CONNECT_MESSAGE_TYPE,
  SPACE_HELLO_MESSAGE_TYPE,
  SPACE_LEAVING_MESSAGE_TYPE,
  SPACE_LIMITS,
  SPACE_REPORT_MESSAGE_TYPE,
} from "../sdk/spaceProtocol";
import * as spaceApi from "../api/spaceApi";
import { SPACE_PENDING_INPUT_ARM_DELAY_MS } from "./SpacePendingInputPopover";
import { FRAME_ERROR_THROTTLE_MS } from "./spaceFrameErrors";
import {
  setEmbedRoot,
  setEmbedScopeRoot,
  setOmnigentHostConfig,
  type SpaceFrameHostProps,
} from "@/lib/host";
import { UI_FONT_SIZE_MOBILE_QUERY } from "@/lib/uiFontPreferences";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { SPACES_INFO } from "../ui/testUtils";
import { resetSpaceRailRequests, spaceCount, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { forgetSpaceSessionStarts, setSpaceSessionStarting } from "./spaceSession";
import {
  SPACE_CACHED_READS_MAX_BYTES,
  spaceWatchCache,
  type SpaceWatchCacheContext,
} from "./spaceWatchCache";
import { resetSpaceComposerDock, useSpaceComposerDock } from "@/lib/spaceComposerDock";
import { useSpaceComposerQuotes, type SpaceComposerQuote } from "@/lib/spaceComposerQuotes";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import * as sessionsApi from "@/lib/sessionsApi";
import { ApiError } from "@/lib/apiError";
import * as projectsApi from "@/lib/projectsApi";
import type * as spaceTickets from "./spaceTickets";
import { subscribeSpacePush } from "./spacePushSocket";
import type * as spacePushSocket from "./spacePushSocket";

// The real subscription runs unless a test reads the listener the frame hands it.
vi.mock("./spacePushSocket", async (importActual) => {
  const actual = await importActual<typeof spacePushSocket>();
  return { ...actual, subscribeSpacePush: vi.fn(actual.subscribeSpacePush) };
});

// The frame's ticket reads go to this spy, so a test sees which project and viewer they were for.
const ticketRead = vi.hoisted(() =>
  vi.fn(async (..._args: unknown[]) => ({ items: [], nextCursor: null })),
);
vi.mock("./spaceTickets", async (importActual) => ({
  ...(await importActual<typeof spaceTickets>()),
  createSpaceTicketReader: () => ({ read: ticketRead }),
}));

// A named project's name lookup goes through the project read; the test answers it per project.
vi.mock("@/lib/projectsApi", async (importActual) => ({
  ...(await importActual<typeof projectsApi>()),
  getProject: vi.fn(),
}));

vi.mock("../api/spaceApi", async (importActual) => ({
  ...(await importActual<typeof spaceApi>()),
  reportSpaceFrameError: vi.fn(() => Promise.resolve()),
}));

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  getSession: vi.fn(),
  approve: vi.fn(),
}));

// The New automation form needs the server's agents and hosts; here it only shows its draft.
vi.mock("../ui/CreateSpaceAutomationDialog", () => ({
  CreateSpaceAutomationDialog: ({
    draft,
  }: {
    draft: { name: string; prompt: string; schedule?: string };
  }) => (
    <div role="dialog" aria-label="New automation">
      <span data-testid="automation-name">{draft.name}</span>
      <span data-testid="automation-prompt">{draft.prompt}</span>
      <span data-testid="automation-schedule">{draft.schedule ?? ""}</span>
    </div>
  ),
}));

class FakePort {
  postMessage = vi.fn();
  addEventListener = vi.fn();
  removeEventListener = vi.fn();
  start = vi.fn();
  close = vi.fn();
}

class FakeMessageChannel {
  static created: FakeMessageChannel[] = [];
  port1 = new FakePort();
  port2 = new FakePort();
  constructor() {
    FakeMessageChannel.created.push(this);
  }
}

const APP: Space = {
  id: "app-1",
  name: "Team board",
  owner_id: "owner@example.com",
  viewer_id: "viewer@example.com",
  viewer_principal_id: "42",
  published_revision: "rev-1",
  version: "v1",
  permissions: { read: true, write_data: true, publish: false, manage: false },
};
const CONTENT: SpaceContent = {
  revision_id: "rev-1",
  html: "<!DOCTYPE html><html><head><title>Board</title></head><body>Hi</body></html>",
  sdk_version: 1,
  capabilities: ["data.read", "unknown.capability"],
};

function queriedProject(path: string): string | null {
  return new URL(path, "https://omnigent.example.com").searchParams.get("project_id");
}

function renderFrame(info: ServerInfo | "loading" = "loading") {
  const view = render(
    <CapabilitiesProvider info={info}>
      <MemoryRouter>
        <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} />
      </MemoryRouter>
    </CapabilitiesProvider>,
  );
  const frame = () => view.container.querySelector("iframe") as HTMLIFrameElement;
  return { ...view, frame };
}

/** The frame ID and nonce the app's host document for the space carries. */
function mountOf(frame: HTMLIFrameElement): { frameId: string; nonce: string } {
  const srcDoc = frame.getAttribute("srcdoc") ?? "";
  const frameId = /data-frame-id="([^"]+)"/.exec(srcDoc)?.[1] ?? "";
  const nonce = /data-nonce="([^"]+)"/.exec(srcDoc)?.[1] ?? "";
  return { frameId, nonce };
}

function greet(source: MessageEventSource | null, data: unknown) {
  act(() => {
    window.dispatchEvent(new MessageEvent("message", { data, source }));
  });
}

beforeEach(() => {
  FakeMessageChannel.created = [];
  vi.stubGlobal("MessageChannel", FakeMessageChannel);
  // A remembered Allow must not carry from one test into the next.
  window.localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  resetSpaceRailRequests();
  window.localStorage.clear();
});

describe("buildSpaceHostDocument", () => {
  it("embeds the space document in a sandboxed frame under a frame-src policy", () => {
    const hostDocument = buildSpaceHostDocument("<p>Hi</p>", { frameId: "frame-1", nonce: "n-1" });

    expect(hostDocument).toContain(`content="frame-src 'none'"`);
    expect(hostDocument).toContain('data-frame-id="frame-1"');
    expect(hostDocument).toContain('data-nonce="n-1"');
    expect(hostDocument).toContain('sandbox="allow-scripts"');
    expect(hostDocument).toContain('title="Space content"');
    expect(hostDocument).toContain('srcdoc="&lt;p&gt;Hi&lt;/p&gt;"');
  });

  /** Runs the host document's relay with stub windows and returns the handles the tests drive. */
  function runRelay() {
    const hostDocument = buildSpaceHostDocument("<p>Hi</p>", { frameId: "frame-1", nonce: "n-1" });
    const relayScript = /<script>([\s\S]*?)<\/script>/.exec(hostDocument)?.[1] ?? "";
    const spaceLoadListeners: (() => void)[] = [];
    const spaceWindow = { postMessage: vi.fn() };
    const space = {
      contentWindow: spaceWindow,
      addEventListener: (type: string, listener: () => void) => {
        if (type === "load") spaceLoadListeners.push(listener);
      },
    };
    const parentWindow = { postMessage: vi.fn() };
    const attributes: Record<string, string> = { "data-frame-id": "frame-1", "data-nonce": "n-1" };
    const fakeDocument = {
      getElementById: (id: string) => (id === "space" ? space : null),
      body: { getAttribute: (name: string) => attributes[name] ?? null },
    };
    const messageListeners: ((event: unknown) => void)[] = [];
    const fakeWindow = {
      parent: parentWindow,
      addEventListener: (type: string, listener: (event: unknown) => void) => {
        if (type === "message") messageListeners.push(listener);
      },
    };
    const run = new Function("window", "document", relayScript) as (
      window: unknown,
      document: unknown,
    ) => void;
    run(fakeWindow, fakeDocument);
    const deliver = (event: unknown) => messageListeners.forEach((listener) => listener(event));
    return { spaceLoadListeners, spaceWindow, parentWindow, deliver };
  }

  it("reports a second load of the space frame as leaving, and nothing on the first", () => {
    const { spaceLoadListeners, parentWindow } = runRelay();

    spaceLoadListeners.forEach((listener) => listener());
    expect(parentWindow.postMessage).not.toHaveBeenCalled();

    spaceLoadListeners.forEach((listener) => listener());
    expect(parentWindow.postMessage).toHaveBeenCalledTimes(1);
    expect(parentWindow.postMessage).toHaveBeenCalledWith(
      { type: SPACE_LEAVING_MESSAGE_TYPE, frameId: "frame-1", nonce: "n-1" },
      "*",
    );
  });

  it("forwards the app's messages and their ports to the space, and the space's to the app", () => {
    const { spaceWindow, parentWindow, deliver } = runRelay();
    const transferredPort = { name: "port2" };
    const connectMessage = { type: SPACE_CONNECT_MESSAGE_TYPE, frameId: "frame-1", nonce: "n-1" };

    deliver({ source: parentWindow, data: connectMessage, ports: [transferredPort] });
    expect(spaceWindow.postMessage).toHaveBeenCalledWith(connectMessage, "*", [transferredPort]);

    const helloMessage = { type: SPACE_HELLO_MESSAGE_TYPE, frameId: "frame-1", nonce: "n-1" };
    deliver({ source: spaceWindow, data: helloMessage, ports: [] });
    expect(parentWindow.postMessage).toHaveBeenCalledWith(helloMessage, "*");
  });

  it("ignores messages from any window other than the app and the space frame", () => {
    const { spaceWindow, parentWindow, deliver } = runRelay();
    const unrelated = { postMessage: vi.fn() };

    deliver({ source: unrelated, data: { type: SPACE_CONNECT_MESSAGE_TYPE }, ports: [{}] });
    deliver({ source: unrelated, data: { type: SPACE_HELLO_MESSAGE_TYPE }, ports: [] });

    expect(spaceWindow.postMessage).not.toHaveBeenCalled();
    expect(parentWindow.postMessage).not.toHaveBeenCalled();
  });
});

describe("buildSpaceFrameDocument", () => {
  it("puts the design kit and an empty theme style before the bootstrap and the page", () => {
    const document = buildSpaceFrameDocument(CONTENT.html, "window.boot = 1;");
    const kit = document.indexOf('<style id="omni-kit">');
    const theme = document.indexOf('<style id="omni-theme"></style>');
    const bootstrap = document.indexOf("<script>window.boot = 1;</script>");
    expect(kit).toBeGreaterThan(0);
    expect(theme).toBeGreaterThan(kit);
    expect(bootstrap).toBeGreaterThan(theme);
    expect(document).toContain(".omni-page {");
  });
  it("puts the CSP and the bootstrap first, after the doctype", () => {
    const document = buildSpaceFrameDocument(CONTENT.html, "window.boot = 1;");

    expect(document.startsWith("<!DOCTYPE html><meta http-equiv")).toBe(true);
    expect(document).toContain(`content="${SPACE_CONTENT_SECURITY_POLICY}"`);
    expect(document.indexOf("window.boot = 1;")).toBeLessThan(document.indexOf("<html>"));
    expect(document.match(/<!doctype/gi)).toHaveLength(1);
  });

  it("adds a doctype to HTML without one", () => {
    expect(buildSpaceFrameDocument("<p>Hi</p>", "").startsWith("<!DOCTYPE html><meta")).toBe(true);
  });

  it("sets a content security policy that lists no network sources", () => {
    expect(SPACE_CONTENT_SECURITY_POLICY).toContain("connect-src 'none'");
    expect(SPACE_CONTENT_SECURITY_POLICY).toContain("default-src 'none'");
    expect(SPACE_CONTENT_SECURITY_POLICY).toContain("webrtc 'block'");
  });
});

describe("selectionPopupPosition", () => {
  const AREA = { left: 100, top: 50, right: 900, bottom: 650 };

  it("centers the popup above the selection", () => {
    expect(selectionPopupPosition(AREA, { x: 300, y: 200, width: 100, height: 20 })).toEqual({
      x: 450,
      y: 250,
    });
  });

  it("keeps a rectangle the frame reports anywhere within the frame's area", () => {
    expect(selectionPopupPosition(AREA, { x: -5_000, y: 99_999, width: 10, height: 10 })).toEqual({
      x: 260,
      y: 650,
    });
    expect(selectionPopupPosition(AREA, { x: 9_000, y: -400, width: 10, height: 10 })).toEqual({
      x: 740,
      y: 90,
    });
  });
});

describe("SpaceFrame", () => {
  afterEach(() => setOmnigentHostConfig({}));

  it("gives a host's own frame the ID its SDK greets with", () => {
    const hostFrame = vi.fn((_props: SpaceFrameHostProps) => <div />);
    setOmnigentHostConfig({ spaceFrame: hostFrame });
    render(
      <MemoryRouter>
        <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} />
      </MemoryRouter>,
    );

    const props = hostFrame.mock.calls.at(-1)![0];
    // The host can match its frame to the messages it relays: the bootstrap names this ID.
    expect(props.frameId).toMatch(/^omnigent-space-/);
    expect(props.htmlContent).toContain(`"frameId":"${props.frameId}"`);
  });

  it("runs the space in a scripts-only sandbox", () => {
    const { frame } = renderFrame();

    expect(frame().getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame().getAttribute("srcdoc")).toContain("Content-Security-Policy");
  });

  it("hands a port to the frame's own window after a hello with this mount's nonce", () => {
    const { frame } = renderFrame();
    const frameWindow = frame().contentWindow as Window;
    const posted = vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    const { frameId, nonce } = mountOf(frame());

    greet(window, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce: "wrong" });
    expect(posted).not.toHaveBeenCalled();

    expect(useSpaceRailRequest.getState().frameConnections["app-1"]).toBeUndefined();
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    // The space beside New session waits for this to hand its full screen to the session.
    expect(useSpaceRailRequest.getState().frameConnections["app-1"]).toBe(1);

    const channel = FakeMessageChannel.created[0];
    expect(posted).toHaveBeenCalledWith({ type: SPACE_CONNECT_MESSAGE_TYPE, frameId, nonce }, "*", [
      channel.port2,
    ]);
    expect(channel.port1.postMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "init",
        context: expect.objectContaining({
          app: { id: "app-1", name: "Team board" },
          // Never the viewer's login: an older server's principal ID, and no name.
          viewer: { id: "42", displayName: null },
          capabilities: ["data.read"],
          permissions: { writeData: true, writeOwnData: true, publish: false },
        }),
      }),
    );

    // One port per document: a second hello gets nothing.
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    expect(posted).toHaveBeenCalledTimes(1);
  });

  it("tells the frame its space session is starting, at connect and as it changes", () => {
    setSpaceSessionStarting("app-1", true);
    try {
      const { frame } = renderFrame();
      const frameWindow = frame().contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      const { frameId, nonce } = mountOf(frame());
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
      const port = FakeMessageChannel.created[0].port1;
      const events = () =>
        port.postMessage.mock.calls
          .map(([message]) => message as { kind?: string; starting?: boolean })
          .filter((message) => message.kind === "event");

      expect(events()).toEqual([{ v: 1, kind: "event", event: "agent.starting", starting: true }]);
      // Another space's session doesn't concern this frame.
      act(() => setSpaceSessionStarting("app-2", true));
      expect(events()).toHaveLength(1);
      act(() => setSpaceSessionStarting("app-1", false));
      expect(events().at(-1)).toEqual({
        v: 1,
        kind: "event",
        event: "agent.starting",
        starting: false,
      });
    } finally {
      forgetSpaceSessionStarts();
    }
  });

  it("tells space code only the space-scoped viewer ID and a real name, never the login", () => {
    const view = render(
      <MemoryRouter>
        <SpaceFrame
          app={APP}
          content={{ ...CONTENT, viewer: { id: "u_opaque", display_name: "Ada" } }}
          onRevisionChanged={() => {}}
        />
      </MemoryRouter>,
    );
    const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
    const frameWindow = frame.contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    const { frameId, nonce } = mountOf(frame);
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    const channel = FakeMessageChannel.created.at(-1) as FakeMessageChannel;
    const init = (channel.port1.postMessage as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(init.context.viewer).toEqual({ id: "u_opaque", displayName: "Ada" });
    expect(JSON.stringify(init)).not.toContain("viewer@example.com");
  });

  it("tells space code only that tickets can be read here, never which project", () => {
    const initFor = (capabilities: string[], ticketsProject?: { id: string; name: string }) => {
      const view = render(
        <MemoryRouter>
          <SpaceFrame
            app={APP}
            content={{ ...CONTENT, capabilities }}
            onRevisionChanged={() => {}}
            ticketsProject={ticketsProject}
          />
        </MemoryRouter>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      const { frameId, nonce } = mountOf(frame);
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
      const channel = FakeMessageChannel.created.at(-1) as FakeMessageChannel;
      const init = (channel.port1.postMessage as ReturnType<typeof vi.fn>).mock.calls[0][0];
      view.unmount();
      return init;
    };
    const project = { id: "project-1", name: "Payments" };
    // Any frame code can read the raw init message, so the project must not be in it at all.
    const namesProject = (init: unknown) => /project-1|Payments/.test(JSON.stringify(init));

    const bound = initFor(["data.read", "tickets.read"], project);
    expect(bound.context.ticketsAvailable).toBe(true);
    expect(namesProject(bound)).toBe(false);

    // Without the capability the frame is not even told a project is there.
    const withoutCapability = initFor(["data.read"], project);
    expect(withoutCapability.context).not.toHaveProperty("ticketsAvailable");
    expect(namesProject(withoutCapability)).toBe(false);

    const standalone = initFor(["data.read", "tickets.read"], undefined);
    expect(standalone.context).not.toHaveProperty("ticketsAvailable");
    // A standalone space may name a project; the frame learns that it can, never which one.
    expect(standalone.context.ticketProjectsAvailable).toBe(true);
    expect(namesProject(standalone)).toBe(false);
    expect(withoutCapability.context).not.toHaveProperty("ticketProjectsAvailable");
  });

  it("reads tickets as the viewer known when the page asks, not when it connected", async () => {
    ticketRead.mockClear();
    const frameFor = (viewerId: string | null) => (
      <MemoryRouter>
        <SpaceFrame
          app={{ ...APP, permissions: { ...APP.permissions, manage: true } }}
          content={{ ...CONTENT, capabilities: ["data.read", "tickets.read"] }}
          onRevisionChanged={() => {}}
          ticketsProject={{ id: "project-1", name: "Payments" }}
          ticketsViewerId={viewerId}
          ticketsActive
        />
      </MemoryRouter>
    );
    // The frame connects before the viewer's identity has loaded.
    const view = render(frameFor(null));
    const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
    const frameWindow = frame.contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
    const port = (FakeMessageChannel.created.at(-1) as FakeMessageChannel).port1;
    const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
    const list = (id: string) =>
      act(async () => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id,
              method: "tickets.v1.list",
              params: {},
              deadlineMs: 5_000,
            },
          }),
        );
      });

    await list("t1");
    const allow = await screen.findByRole("button", { name: "Allow" });
    const realNow = Date.now.bind(Date);
    const clock = vi
      .spyOn(Date, "now")
      .mockImplementation(() => realNow() + SPACE_PENDING_INPUT_ARM_DELAY_MS);
    fireEvent.click(allow);
    clock.mockRestore();
    await waitFor(() => expect(ticketRead).toHaveBeenCalledOnce());
    expect(ticketRead).toHaveBeenLastCalledWith(
      { projectId: "project-1", viewerId: null },
      expect.anything(),
      expect.anything(),
    );

    // The identity arrives; the same connection's next read uses it.
    view.rerender(frameFor("viewer@example.com"));
    await list("t2");
    await waitFor(() => expect(ticketRead).toHaveBeenCalledTimes(2));
    expect(ticketRead).toHaveBeenLastCalledWith(
      { projectId: "project-1", viewerId: "viewer@example.com" },
      expect.anything(),
      expect.anything(),
    );
    expect(FakeMessageChannel.created.at(-1)?.port1).toBe(port);
  });

  describe("watch cache hand-off", () => {
    const frameContext: SpaceWatchCacheContext = {
      origin: window.location.origin,
      viewerId: "42",
      appId: "app-1",
      revisionId: "rev-1",
      capabilities: ["data.read"],
      permissions: { writeData: true, writeOwnData: true, publish: false },
      sessionId: "session-1",
    };
    const page = {
      method: "data.v1.list" as const,
      params: { collection: "cards", limit: 100 },
      result: { items: [{ id: "c1" }], nextCursor: null },
    };

    function initFor(props: { preview?: boolean; sessionId?: string }) {
      const view = render(
        <MemoryRouter>
          <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} {...props} />
        </MemoryRouter>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      const channel = FakeMessageChannel.created.at(-1) as FakeMessageChannel;
      return (channel.port1.postMessage as ReturnType<typeof vi.fn>).mock.calls[0][0].context;
    }

    beforeEach(() => spaceWatchCache.clear());
    afterEach(() => spaceWatchCache.clear());

    function keep(context = frameContext) {
      spaceWatchCache.store(context, page, spaceWatchCache.begin(context));
    }

    it("adds the reads kept for the frame's own context and leaves the field out otherwise", () => {
      expect(initFor({ sessionId: "session-1" })).not.toHaveProperty("cachedReads");
      keep();
      expect(initFor({ sessionId: "session-1" }).cachedReads).toEqual([
        { ...page, readAt: expect.any(String), expiresAt: expect.any(String) },
      ]);
    });

    it("leaves out pages beyond the budget, keeping the most recent", () => {
      const text = "x".repeat(SPACE_CACHED_READS_MAX_BYTES / 2);
      const big = (collection: string) => ({
        ...page,
        params: { collection, limit: 100 },
        result: { items: [{ id: "c1", text }], nextCursor: null },
      });
      for (const collection of ["a", "b", "c"]) {
        spaceWatchCache.store(frameContext, big(collection), spaceWatchCache.begin(frameContext));
      }
      const reads = initFor({ sessionId: "session-1" }).cachedReads;
      expect(
        reads.map((read: { params: { collection: string } }) => read.params.collection),
      ).toEqual(["c"]);
    });

    it("takes the viewer, app, revision, access and session from the frame", () => {
      keep({ ...frameContext, sessionId: "session-2" });
      keep({ ...frameContext, viewerId: "7" });
      keep({ ...frameContext, capabilities: ["data.read", "data.write"] });
      keep({ ...frameContext, appId: "app-2" });
      keep({ ...frameContext, revisionId: "rev-2" });
      keep({ ...frameContext, permissions: { writeData: false, publish: false } });
      expect(initFor({ sessionId: "session-1" })).not.toHaveProperty("cachedReads");
      expect(initFor({})).not.toHaveProperty("cachedReads");
      keep({ ...frameContext, sessionId: null });
      expect(initFor({}).cachedReads).toHaveLength(1);
    });

    it("never hands reads to a template preview", () => {
      keep();
      expect(initFor({ preview: true, sessionId: "session-1" })).not.toHaveProperty("cachedReads");
    });
  });

  describe("actions", () => {
    beforeEach(() => {
      // The page has transient activation, as after any click in Omnigent.
      Object.defineProperty(navigator, "userActivation", {
        value: { isActive: true },
        configurable: true,
      });
    });
    afterEach(() => {
      Reflect.deleteProperty(navigator, "userActivation");
    });

    function connectFrame() {
      const view = renderFrame();
      const frameWindow = view.frame().contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(view.frame()) });
      const port = FakeMessageChannel.created[0].port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      const requestAction = async (id: string) => {
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id,
                method: "agent.v1.request",
                params: { action: "run_card", params: {} },
                deadlineMs: 5_000,
              },
            }),
          );
        });
        let response: { error?: { message: string } } | undefined;
        await waitFor(() => {
          response = port.postMessage.mock.calls
            .map(
              ([message]) => message as { kind: string; id: string; error?: { message: string } },
            )
            .find((message) => message.kind === "response" && message.id === id);
          expect(response).toBeDefined();
        });
        return response?.error?.message ?? "";
      };
      return { ...view, requestAction };
    }

    it("refuses an action when the activation came from the host page alone", async () => {
      const { requestAction, getByText } = connectFrame();
      render(<button type="button">Composer</button>);

      fireEvent.pointerDown(getByText("Composer"));

      expect(await requestAction("r1")).toContain("only right after a click in the space");
    });

    describe("Home tab routing", () => {
      const editor = { ...APP, permissions: { ...APP.permissions, publish: true } };
      const homeProject = { id: "project-1", name: "Payments" };
      const HostedComposer = ({ sessionId }: { sessionId: string }) => (
        <div data-testid="home-session-composer">{sessionId}</div>
      );
      let posted: { path: string; body: string }[];
      let lookups: string[];
      let registered: string;
      let releaseRegistration: () => void;
      let holdRegistration: Promise<void>;
      let registrationAnswer: { status: number; body: unknown };
      let homeAnswer: "router" | "none" | "fails";

      // A stateful stand-in for the server: a successful registration replaces the viewer's session.
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });

      beforeEach(() => {
        posted = [];
        lookups = [];
        registered = "s_1";
        registrationAnswer = { status: 200, body: undefined };
        homeAnswer = "router";
        holdRegistration = Promise.resolve();
        releaseRegistration = () => {};
        vi.stubGlobal(
          "fetch",
          vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
            const path = String(url);
            const method = init?.method ?? "GET";
            if (path.endsWith("/actions") && method === "POST") {
              return json({ id: "a1", version: "v1", value: { action: "run_card", params: {} } });
            }
            if (path === "/v1/spaces/app-1/session" && method === "PUT") {
              await holdRegistration;
              if (registrationAnswer.status !== 200) {
                return json(registrationAnswer.body, registrationAnswer.status);
              }
              registered = JSON.parse(String(init?.body)).session_id;
              return json({ session_id: registered, version: "v2" });
            }
            if (
              path === "/v1/spaces/app-1/session" ||
              path.startsWith("/v1/spaces/app-1/session?")
            ) {
              const project = queriedProject(path);
              if (project !== null) lookups.push(project);
              if (project !== null && homeAnswer === "fails") {
                return json({ error: { code: "INTERNAL", message: "No" } }, 500);
              }
              const routed = project === "project-1" && homeAnswer === "router";
              return json({
                session_id: registered,
                version: "v",
                ...(routed ? { home_session_id: "s_router" } : {}),
              });
            }
            if (path.endsWith("/events") && method === "POST") {
              posted.push({ path, body: String(init?.body ?? "") });
            }
            return json({ items: [] });
          }),
        );
      });
      afterEach(() => {
        vi.unstubAllGlobals();
        resetSpaceComposerDock();
      });

      // Requests an action from the frame, and returns the frame's port and view without waiting.
      function startFrameAction(
        ticketsProject?: { id: string; name: string },
        withHostedComposer = false,
      ) {
        const view = render(
          <MemoryRouter>
            <SpaceFrame
              app={editor}
              content={CONTENT}
              onRevisionChanged={() => {}}
              ticketsProject={ticketsProject}
              hostedComposer={withHostedComposer ? HostedComposer : undefined}
            />
          </MemoryRouter>,
        );
        const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
        const frameWindow = frame.contentWindow as Window;
        vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
        greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
        const port = FakeMessageChannel.created.at(-1)?.port1 as FakeMessageChannel["port1"];
        const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
        act(() => frame.focus());
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id: "r1",
                method: "agent.v1.request",
                params: { action: "run_card", params: {} },
                deadlineMs: 5_000,
              },
            }),
          );
        });
        return { port, view, frame, onMessage };
      }

      // The bridge's answer to the action's own request.
      async function receiptOf(port: FakeMessageChannel["port1"]) {
        return waitFor(() => {
          const found = port.postMessage.mock.calls
            .map(([message]) => message as { kind: string; id: string; result?: unknown })
            .find((message) => message.kind === "response" && message.id === "r1");
          expect(found).toBeDefined();
          return found;
        });
      }

      async function sendAction(ticketsProject?: { id: string; name: string }) {
        const { port, view } = startFrameAction(ticketsProject);
        const receipt = await receiptOf(port);
        view.unmount();
        return receipt;
      }

      it("routes a Home action to the router, which later ordinary actions also reach", async () => {
        // Before any Home action, an ordinary action goes to the viewer's own session.
        expect(await sendAction()).toMatchObject({ result: { actionId: "a1", delivery: "sent" } });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_1/events"]);
        expect(lookups).toEqual([]);
        posted = [];

        // The Home action registers the router session, then reaches it.
        expect(await sendAction(homeProject)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(lookups).toEqual(["project-1"]);
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_router/events"]);
        // The message is JSON inside a JSON event, so the quotes around the action ID are escaped.
        expect(posted[0].body).toContain("Space action");
        expect(posted[0].body).toMatch(/action_id\\?":\\?"a1/);
        posted = [];

        // The registration persists: a later ordinary action reaches the router session too.
        expect(await sendAction()).toMatchObject({ result: { actionId: "a1", delivery: "sent" } });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_router/events"]);
        // Only the Home action named its project.
        expect(lookups).toEqual(["project-1"]);
      });

      it("keeps Home Reply in place after routing an action to the router", async () => {
        const { port, view, frame, onMessage } = startFrameAction(homeProject, true);
        expect(await receiptOf(port)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(lookups).toEqual(["project-1"]);
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_router/events"]);

        act(() => frame.focus());
        act(() =>
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id: "selection-1",
                method: "ui.v1.selection",
                params: {
                  selection: {
                    text: "Signups climbed",
                    rect: { x: 10, y: 10, width: 40, height: 12 },
                    occurrence: 1,
                  },
                },
                deadlineMs: 5_000,
              },
            }),
          ),
        );
        fireEvent.click(screen.getByRole("button", { name: /Reply/ }));
        await waitFor(() => {
          expect(useSpaceComposerDock.getState()).toMatchObject({
            open: true,
            sessionId: "s_router",
            spaceId: editor.id,
          });
          expect(screen.getByTestId("home-session-composer")).toHaveTextContent("s_router");
        });
        view.unmount();
      });

      it("sends nothing until the router registration completes", async () => {
        holdRegistration = new Promise<void>((resolve) => {
          releaseRegistration = resolve;
        });
        const { port, view } = startFrameAction(homeProject);
        await waitFor(() =>
          expect(
            vi.mocked(fetch).mock.calls.some(([url, init]) => {
              return String(url).endsWith("/session") && init?.method === "PUT";
            }),
          ).toBe(true),
        );
        // The registration is in flight: no message has reached any session yet.
        expect(posted).toEqual([]);
        releaseRegistration();
        expect(await receiptOf(port)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_router/events"]);
        view.unmount();
      });

      it("delivers to the viewer's own session when the server doesn't answer home_session_id", async () => {
        // An older server answers the lookup without the Home field, so nothing is registered.
        homeAnswer = "none";
        expect(await sendAction(homeProject)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_1/events"]);
        expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
      });

      it("delivers to the viewer's own session when the router can't be registered", async () => {
        registrationAnswer = {
          status: 403,
          body: { error: { code: "PERMISSION_DENIED", message: "No" } },
        };
        expect(await sendAction(homeProject)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_1/events"]);
      });

      it("delivers to the viewer's own session when the Home lookup fails, then again once it works", async () => {
        homeAnswer = "fails";
        expect(await sendAction(homeProject)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_1/events"]);
        posted = [];
        homeAnswer = "router";
        expect(await sendAction(homeProject)).toMatchObject({
          result: { actionId: "a1", delivery: "sent" },
        });
        expect(posted.map(({ path }) => path)).toEqual(["/v1/sessions/s_router/events"]);
      });
    });

    it("takes one action per click inside the space", async () => {
      const { requestAction, frame } = connectFrame();

      act(() => frame().focus());
      // Past the gesture check, the viewer's access decides (this viewer cannot edit the space).
      expect(await requestAction("r1")).toContain("needs Can edit space access");
      expect(await requestAction("r2")).toContain("only right after a click in the space");
    });
  });

  describe("pages the space opens", () => {
    beforeEach(() => {
      Object.defineProperty(navigator, "userActivation", {
        value: { isActive: true },
        configurable: true,
      });
    });
    afterEach(() => {
      Reflect.deleteProperty(navigator, "userActivation");
      delete window.__OMNIGENT_BASE_PATH__;
    });

    function connectAndClick(info?: ServerInfo) {
      const view = renderFrame(info);
      const frameWindow = view.frame().contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(view.frame()) });
      const port = FakeMessageChannel.created[0].port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      // A click inside the space lets it open one page.
      act(() => view.frame().focus());
      const call = (method: string, params: Record<string, unknown>) =>
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: { v: 1, kind: "request", id: "n1", method, params, deadlineMs: 5_000 },
            }),
          );
        });
      return { ...view, call, port };
    }

    it("shows the space beside a session it opens in the panel, without sending it actions", async () => {
      const fetchMock = vi.fn(
        async () =>
          new Response(JSON.stringify({ items: [] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      );
      vi.stubGlobal("fetch", fetchMock);
      const { call } = connectAndClick();

      call("navigation.v1.openSession", { sessionId: "s2", display: "panel" });

      // Linked to the session first, so its side panel lists the space to show.
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());
      const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
      expect(String(url)).toContain("/v1/spaces/app-1/sessions/s2");
      expect(init.method).toBe("PUT");
      expect(JSON.parse(String(init.body))).toEqual({ linked: true, handles_actions: false });
      await waitFor(() =>
        expect(useSpaceRailRequest.getState().requested).toMatchObject({
          conversationId: "s2",
          key: "space:app-1",
        }),
      );
    });

    it("hands a message it writes for a new session to the Create session menu to show first", () => {
      act(() => useSpaceRailRequest.setState({ fullScreenSpaceId: "app-1" }));
      const { call } = connectAndClick();

      call("navigation.v1.newSession", { prompt: "Rewrite every card", display: "panel" });

      const state = useSpaceRailRequest.getState();
      expect(state.createSessionMenuRequested).toBe(true);
      expect(state.createSessionReview).toMatchObject({
        spaceId: "app-1",
        spaceName: "Team board",
      });
      // The menu shows the whole message Create session would send.
      expect(state.createSessionReview?.prompt).toContain("Rewrite every card");
    });

    it("asks for no review when the space's new session carries no message", () => {
      act(() => useSpaceRailRequest.setState({ fullScreenSpaceId: "app-1" }));
      const { call } = connectAndClick();

      call("navigation.v1.newSession", { display: "panel" });

      expect(useSpaceRailRequest.getState().createSessionMenuRequested).toBe(true);
      expect(useSpaceRailRequest.getState().createSessionReview).toBeNull();
    });

    it("opens New automation over the space, even when asked for a new tab", () => {
      const opened = vi.spyOn(window, "open").mockImplementation(() => null);
      const { call } = connectAndClick(SPACES_INFO);

      call("navigation.v1.newAutomation", {
        name: "Next step from Team board",
        prompt: "Check the error rate.",
        schedule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        display: "tab",
      });

      expect(opened).not.toHaveBeenCalled();
      expect(screen.getByRole("dialog", { name: "New automation" })).toBeInTheDocument();
      expect(screen.getByTestId("automation-name")).toHaveTextContent("Next step from Team board");
      // The prompt names the space it came from, so the run can reach it.
      expect(screen.getByTestId("automation-prompt")).toHaveTextContent(
        /Check the error rate\..*"Team board" \(space_id app-1\)/,
      );
      expect(screen.getByTestId("automation-schedule")).toHaveTextContent(
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
      );
    });

    it("refuses New automation where automations are off, opening nothing", async () => {
      const { call, port } = connectAndClick({ ...SPACES_INFO, automations_enabled: false });

      call("navigation.v1.newAutomation", { name: "Next step", prompt: "Check it." });

      await waitFor(() =>
        expect(port.postMessage).toHaveBeenCalledWith(
          expect.objectContaining({
            kind: "response",
            id: "n1",
            ok: false,
            error: expect.objectContaining({ code: "UNAVAILABLE" }),
          }),
        ),
      );
      expect(screen.queryByRole("dialog", { name: "New automation" })).toBeNull();
    });

    it("opens a page in a new tab under the deployment's base path", () => {
      window.__OMNIGENT_BASE_PATH__ = "/app";
      const opened = vi.spyOn(window, "open").mockImplementation(() => null);
      const { call } = connectAndClick();

      call("navigation.v1.openSession", { sessionId: "s2", display: "tab" });

      expect(opened).toHaveBeenCalledWith(
        `${window.location.origin}/app/c/s2`,
        "_blank",
        "noopener,noreferrer",
      );
    });

    it("opens an external https URL in a new tab on a click inside the space, and refuses without a gesture or in preview", () => {
      const opened = vi.spyOn(window, "open").mockImplementation(() => null);
      const { call, port } = connectAndClick();

      // With a fresh gesture: opens in a new tab with noopener,noreferrer.
      call("navigation.v1.openUrl", { url: "https://example.com/docs?page=2" });
      expect(opened).toHaveBeenCalledWith(
        "https://example.com/docs?page=2",
        "_blank",
        "noopener,noreferrer",
      );
      expect(port.postMessage.mock.calls.at(-1)?.[0]).toMatchObject({
        ok: true,
        result: { opened: true },
      });

      // Without a fresh gesture: refused and nothing opens.
      opened.mockClear();
      call("navigation.v1.openUrl", { url: "https://example.com/second" });
      expect(opened).not.toHaveBeenCalled();
      expect(port.postMessage.mock.calls.at(-1)?.[0]).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      });
    });

    it("refuses navigation.v1.openUrl in template preview mode", () => {
      const opened = vi.spyOn(window, "open").mockImplementation(() => null);
      const view = render(
        <MemoryRouter>
          <SpaceFrame app={APP} content={CONTENT} preview onRevisionChanged={() => {}} />
        </MemoryRouter>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      // Establish a focused-frame gesture so denial proves preview disables navigation itself.
      frame.focus();
      fireEvent.blur(window);
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id: "r-preview",
              method: "navigation.v1.openUrl",
              params: { url: "https://example.com/preview" },
              deadlineMs: 5_000,
            },
          }),
        );
      });
      expect(opened).not.toHaveBeenCalled();
      expect(port.postMessage.mock.calls.at(-1)?.[0]).toMatchObject({
        id: "r-preview",
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      });
    });
  });

  describe("the viewer's sessions", () => {
    let now: number;
    beforeEach(() => {
      now = Date.now();
      vi.spyOn(Date, "now").mockImplementation(() => now);
    });
    afterEach(() => vi.mocked(Date.now).mockRestore());

    function answerAfterArming(button: HTMLElement) {
      now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
      fireEvent.click(button);
    }

    function connectWithSessions({
      app = APP,
      content = {},
    }: { app?: Space; content?: Partial<SpaceContent> } = {}) {
      const view = render(
        <MemoryRouter>
          <SpaceFrame
            app={app}
            content={{
              ...CONTENT,
              capabilities: ["data.read", "sessions.read"],
              ...content,
            }}
            onRevisionChanged={() => {}}
          />
        </MemoryRouter>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      const list = (id: string) =>
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id,
                method: "sessions.v1.list",
                params: {},
                deadlineMs: 5_000,
              },
            }),
          );
        });
      const responseFor = (id: string) =>
        port.postMessage.mock.calls
          .map(([message]) => message as { kind: string; id: string; ok?: boolean })
          .find((message) => message.kind === "response" && message.id === id);
      return { view, list, responseFor };
    }

    it("lists them only after the viewer allows it, asking once per page", async () => {
      const fetchMock = vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              data: [{ id: "s1", title: "Ship it", status: "idle" }],
              has_more: false,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
      );
      vi.stubGlobal("fetch", fetchMock);
      const { list, responseFor } = connectWithSessions();

      list("r1");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      // Nothing is read before the viewer answers.
      expect(fetchMock).not.toHaveBeenCalled();
      answerAfterArming(screen.getByRole("button", { name: "Allow" }));
      await waitFor(() => expect(responseFor("r1")).toMatchObject({ ok: true }));
      const [url] = fetchMock.mock.calls[0] as unknown as [string];
      expect(String(url)).toContain("/v1/sessions?");

      // Allowed once, a later list in the same page does not ask again.
      list("r2");
      await waitFor(() => expect(responseFor("r2")).toMatchObject({ ok: true }));
      expect(screen.queryByText("Let this space see your sessions?")).toBeNull();
    });

    it("does not ask again after a reload of the same revision, once allowed", async () => {
      const fetchMock = vi.fn(
        async () =>
          new Response(JSON.stringify({ data: [], has_more: false }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      );
      vi.stubGlobal("fetch", fetchMock);
      const { list, responseFor } = connectWithSessions();
      list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
      await waitFor(() => expect(responseFor("r1")).toMatchObject({ ok: true }));

      const frame = () => document.querySelector("iframe") as HTMLIFrameElement;
      // Loads until the space's document leaves its page and the frame is stopped.
      while (frame() !== null) fireEvent.load(frame());
      fireEvent.click(screen.getByRole("button", { name: "Reload space" }));
      const frameWindow = frame().contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame()) });
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id: "r2",
              method: "sessions.v1.list",
              params: {},
              deadlineMs: 5_000,
            },
          }),
        );
      });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      // The reloaded page gets its answer, not only a fetch on its behalf.
      await waitFor(() =>
        expect(
          port.postMessage.mock.calls
            .map(([message]) => message as { kind: string; id: string; ok?: boolean })
            .find((message) => message.kind === "response" && message.id === "r2"),
        ).toMatchObject({ ok: true }),
      );
      expect(screen.queryByText("Let this space see your sessions?")).toBeNull();
    });

    it("asks again after Don't allow and Reload space, which starts a new page load", async () => {
      const fetchMock = vi.fn();
      vi.stubGlobal("fetch", fetchMock);
      const { list } = connectWithSessions();
      list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Don’t allow" }));

      const frame = () => document.querySelector("iframe") as HTMLIFrameElement;
      // Loads until the space's document leaves its page and the frame is stopped.
      while (frame() !== null) fireEvent.load(frame());
      fireEvent.click(screen.getByRole("button", { name: "Reload space" }));
      const frameWindow = frame().contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame()) });
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id: "r2",
              method: "sessions.v1.list",
              params: {},
              deadlineMs: 5_000,
            },
          }),
        );
      });
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("asks again after a reload that shows a new revision of a space the viewer doesn't own", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async () =>
            new Response(JSON.stringify({ data: [], has_more: false }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
        ),
      );
      const first = connectWithSessions();
      first.list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
      await waitFor(() => expect(first.responseFor("r1")).toMatchObject({ ok: true }));
      first.view.unmount();

      // APP belongs to someone else, so its new revision may be someone else's code.
      const second = connectWithSessions({ content: { revision_id: "rev-2" } });
      second.list("r2");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
    });

    it("does not ask again for a new revision of the viewer's own space, once allowed", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async () =>
            new Response(JSON.stringify({ data: [], has_more: false }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
        ),
      );
      const owned = { ...APP, owner_id: APP.viewer_id };
      const first = connectWithSessions({ app: owned });
      first.list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
      await waitFor(() => expect(first.responseFor("r1")).toMatchObject({ ok: true }));
      first.view.unmount();

      const second = connectWithSessions({ app: owned, content: { revision_id: "rev-2" } });
      second.list("r2");
      await waitFor(() => expect(second.responseFor("r2")).toMatchObject({ ok: true }));
      expect(screen.queryByText("Let this space see your sessions?")).toBeNull();
    });

    it("asks again when a new revision of the viewer's own space wants more access", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async () =>
            new Response(JSON.stringify({ data: [], has_more: false }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
        ),
      );
      const owned = { ...APP, owner_id: APP.viewer_id };
      const first = connectWithSessions({
        app: owned,
        content: { capabilities: ["data.read", "sessions.read"] },
      });
      first.list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
      await waitFor(() => expect(first.responseFor("r1")).toMatchObject({ ok: true }));
      first.view.unmount();

      const second = connectWithSessions({
        app: owned,
        content: {
          revision_id: "rev-2",
          capabilities: ["data.read", "sessions.read", "tickets.read"],
        },
      });
      second.list("r2");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
    });

    it("does not remember Don't allow or Not now: a fresh mount asks again", async () => {
      const fetchMock = vi.fn();
      vi.stubGlobal("fetch", fetchMock);
      const first = connectWithSessions();
      first.list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Don’t allow" }));
      await waitFor(() => expect(first.responseFor("r1")).toMatchObject({ ok: false }));
      first.view.unmount();

      const second = connectWithSessions();
      second.list("r2");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      answerAfterArming(screen.getByRole("button", { name: "Not now" }));
      await waitFor(() => expect(second.responseFor("r2")).toMatchObject({ ok: false }));
      second.view.unmount();

      const third = connectWithSessions();
      third.list("r3");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("refuses the list, and reads nothing, when the viewer does not allow it", async () => {
      const fetchMock = vi.fn();
      vi.stubGlobal("fetch", fetchMock);
      const { list, responseFor } = connectWithSessions();

      list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Don’t allow" }));
      await waitFor(() =>
        expect(responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('keeps "Don\'t allow" for the page load: a repeated ask is refused without the dialog', async () => {
      const fetchMock = vi.fn();
      vi.stubGlobal("fetch", fetchMock);
      const { list, responseFor } = connectWithSessions();

      list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Don’t allow" }));
      await waitFor(() => expect(responseFor("r1")).toMatchObject({ ok: false }));

      list("r2");
      await waitFor(() =>
        expect(responseFor("r2")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );
      expect(screen.queryByText("Let this space see your sessions?")).toBeNull();
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it("treats the close button as not now: the call is refused, and the next call asks again", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async () =>
            new Response(JSON.stringify({ data: [], has_more: false }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
        ),
      );
      const { list, responseFor } = connectWithSessions();

      list("r1");
      answerAfterArming(await screen.findByRole("button", { name: "Not now" }));
      await waitFor(() =>
        expect(responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );

      list("r2");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      answerAfterArming(screen.getByRole("button", { name: "Allow" }));
      await waitFor(() => expect(responseFor("r2")).toMatchObject({ ok: true }));
    });

    it("treats Escape as not now: the call is refused, and the next call asks again", async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(
          async () =>
            new Response(JSON.stringify({ data: [], has_more: false }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
        ),
      );
      const { list, responseFor } = connectWithSessions();

      list("r1");
      await screen.findByText("Let this space see your sessions?");
      now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      await waitFor(() =>
        expect(responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );

      list("r2");
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
      answerAfterArming(screen.getByRole("button", { name: "Allow" }));
      await waitFor(() => expect(responseFor("r2")).toMatchObject({ ok: true }));
    });
  });

  describe("the viewer's sessions waiting for input", () => {
    let clockOffset: number;
    const PROMPT = {
      elicitation_id: "eli_1",
      params: { message: "Deploy to staging?", mode: "form", requested_schema: {} },
    };
    beforeEach(() => {
      clockOffset = 0;
      const realNow = Date.now.bind(Date);
      vi.spyOn(Date, "now").mockImplementation(() => realNow() + clockOffset);
      // The page has transient activation, as after any click in Omnigent.
      Object.defineProperty(navigator, "userActivation", {
        value: { isActive: true },
        configurable: true,
      });
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [PROMPT],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      vi.mocked(sessionsApi.approve).mockReset();
      vi.mocked(sessionsApi.approve).mockResolvedValue(
        {} as Awaited<ReturnType<typeof sessionsApi.approve>>,
      );
    });
    afterEach(() => {
      vi.mocked(Date.now).mockRestore();
      Reflect.deleteProperty(navigator, "userActivation");
    });

    const row = (id: string, count: number, updatedAt = 1_700_000_000) =>
      ({
        id,
        title: "Deploy check",
        updated_at: updatedAt,
        created_at: 1_700_000_000,
        pending_elicitations_count: count,
      }) as Conversation;

    /**
     * The Inbox's rows: `local` with answers in flight subtracted, `server` as the server counts.
     * Each is one row per session ID.
     */
    interface Counts {
      local: Record<string, number>;
      server: Record<string, number>;
      /** When the server's rows last changed; a change reloads their snapshots. */
      serverUpdatedAt?: number;
    }
    const sidebarFor = ({ local, server, serverUpdatedAt = 1_700_000_000 }: Counts) =>
      ({
        inboxRows: Object.entries(local).map(([id, count]) => row(id, count)),
        serverInboxRows: Object.entries(server).map(([id, count], index) =>
          row(id, count, serverUpdatedAt + index),
        ),
      }) as never;

    function connectWithPendingInput(initial: Counts) {
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      function Tree({ sidebar, parked = false }: { sidebar: never; parked?: boolean }) {
        return (
          <QueryClientProvider client={queryClient}>
            <SidebarDataContext.Provider value={sidebar}>
              <MemoryRouter>
                <SpaceFrame
                  app={APP}
                  content={{ ...CONTENT, capabilities: ["data.read", "sessions.read"] }}
                  onRevisionChanged={() => {}}
                  parked={parked}
                />
              </MemoryRouter>
            </SidebarDataContext.Provider>
          </QueryClientProvider>
        );
      }
      // What the tree last showed, so one of the two can change alone.
      const shown = { counts: initial, parked: false };
      const rerender = (next: Partial<typeof shown>) => {
        Object.assign(shown, next);
        view.rerender(<Tree sidebar={sidebarFor(shown.counts)} parked={shown.parked} />);
      };
      const view = render(<Tree sidebar={sidebarFor(initial)} />);
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      const port = FakeMessageChannel.created[0].port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      const call = (
        id: string,
        method: string,
        params: Record<string, unknown>,
        deadlineMs = 5_000,
      ) =>
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: { v: 1, kind: "request", id, method, params, deadlineMs },
            }),
          );
        });
      const posted = () =>
        port.postMessage.mock.calls.map(
          ([message]) => message as { kind: string; id?: string; event?: string },
        );
      const responseFor = (id: string) =>
        posted().find((message) => message.kind === "response" && message.id === id);
      const eventsOf = (event: string) => posted().filter((message) => message.event === event);
      const allow = async (id: string, params: Record<string, unknown> = { subscribe: true }) => {
        call(id, "sessions.v1.pendingInput", params);
        const button = await screen.findByRole("button", { name: "Allow" });
        clockOffset += SPACE_PENDING_INPUT_ARM_DELAY_MS;
        fireEvent.click(button);
        await waitFor(() => expect(responseFor(id)).toMatchObject({ ok: true }));
      };
      const show = async (id: string, sessionId: string) => {
        // A click inside the space: focus moving into its frame.
        act(() => {
          (document.activeElement as HTMLElement | null)?.blur();
          frame.focus();
        });
        call(id, "sessions.v1.showPendingInput", {
          sessionId,
          rect: { x: 10, y: 10, width: 40, height: 20 },
        });
        await waitFor(() => expect(responseFor(id)).toBeDefined());
        return (responseFor(id) as unknown as { result?: { token: string } }).result?.token;
      };
      return {
        frame,
        call,
        responseFor,
        eventsOf,
        allow,
        show,
        queryClient,
        setCounts: (counts: Counts) => rerender({ counts }),
        /** Takes the frame off screen, kept running, or shows it again. */
        park: (parked: boolean) => rerender({ parked }),
      };
    }

    it("says which sessions wait once the viewer allows it, and shows one's own card after a click", async () => {
      const { responseFor, eventsOf, allow, show, setCounts } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });

      await allow("p1");
      expect(responseFor("p1")).toMatchObject({
        result: {
          items: [{ sessionId: "sess_1", kind: "permission", count: 1, since: 1_700_000_000 }],
        },
      });
      // Only which session and what kind: nothing of the prompt reaches the frame.
      expect(JSON.stringify(responseFor("p1"))).not.toContain("Deploy to staging?");

      const token = await show("s1", "sess_1");
      const popover = await screen.findByTestId("space-pending-input-popover");
      expect(popover).toHaveAttribute("aria-label", "Team board needs you");
      expect(popover).toHaveTextContent("Deploy to staging?");
      expect(JSON.stringify(responseFor("s1"))).not.toContain("Deploy to staging?");

      // Answered elsewhere: the server stops counting it, the card closes, the frame hears both.
      setCounts({ local: { sess_1: 0 }, server: { sess_1: 0 } });
      await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());
      await waitFor(() => {
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ token, answered: true }),
        ]);
      });
      // The sidebar still lists the session with nothing waiting, so the frame hears it was answered.
      expect(eventsOf("sessions.pendingInput")).toEqual([
        expect.objectContaining({ items: [], answered: ["sess_1"] }),
      ]);
    });

    it("reads no prompts and tells the frame nothing while it is kept off screen, then both at once", async () => {
      const { eventsOf, allow, setCounts, park } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      await allow("p1");
      await waitFor(() => expect(sessionsApi.getSession).toHaveBeenCalled());

      park(true);
      const readsBefore = vi.mocked(sessionsApi.getSession).mock.calls.length;
      // Another session starts waiting while nobody sees the space.
      setCounts({
        local: { sess_1: 1, sess_2: 1 },
        server: { sess_1: 1, sess_2: 1 },
        serverUpdatedAt: 1_700_000_500,
      });
      await act(async () => {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 50);
        });
      });
      expect(vi.mocked(sessionsApi.getSession).mock.calls).toHaveLength(readsBefore);
      expect(eventsOf("sessions.pendingInput")).toEqual([]);

      park(false);
      // Shown again: its sessions' prompts load, and the frame hears who waits now.
      await waitFor(() =>
        expect(vi.mocked(sessionsApi.getSession).mock.calls.length).toBeGreaterThan(readsBefore),
      );
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
          items: expect.arrayContaining([expect.objectContaining({ sessionId: "sess_2" })]),
        }),
      );
    });

    it("asks the frame to return focus when the viewer closes the sheet with Escape", async () => {
      const { eventsOf, allow, show } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });

      await allow("p1");
      const token = await show("s1", "sess_1");
      await screen.findByTestId("space-pending-input-popover");
      // The sheet takes focus when it opens, so Escape reaches it.
      fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });

      await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ token, answered: false }),
        ]),
      );
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputFocus")).toEqual([
          expect.objectContaining({ token }),
        ]),
      );
    });

    it.each([
      ["Escape", () => fireEvent.keyDown(document.activeElement as Element, { key: "Escape" })],
      [
        "Close",
        () => {
          const close = screen.getByRole("button", { name: "Close" });
          fireEvent.pointerDown(close);
          fireEvent.click(close);
        },
      ],
    ])(
      "does not count the focus that returns to the frame after %s as a new gesture",
      async (_, close) => {
        const { frame, call, responseFor, allow, show } = connectWithPendingInput({
          local: { sess_1: 1 },
          server: { sess_1: 1 },
        });
        await allow("p1");
        await show("s1", "sess_1");
        await screen.findByTestId("space-pending-input-popover");
        // Past the one-second spacing of calls, so only the returned focus can refuse the next one.
        await act(async () => {
          await new Promise((resolve) => {
            setTimeout(resolve, 1_050);
          });
        });
        close();
        await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());

        // Closing the sheet put focus back in the frame, and the page still has the first click's
        // activation.
        expect(document.activeElement).toBe(frame);
        expect(navigator.userActivation.isActive).toBe(true);
        call("s2", "sessions.v1.showPendingInput", {
          sessionId: "sess_1",
          rect: { x: 10, y: 10, width: 40, height: 20 },
        });

        await waitFor(() => expect(responseFor("s2")).toBeDefined());
        expect(responseFor("s2")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        });
      },
    );

    it("doesn't ask for focus back when focus moves out of the space during the settling delay", async () => {
      const { eventsOf, allow, show } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });

      await allow("p1");
      const token = await show("s1", "sess_1");
      await screen.findByTestId("space-pending-input-popover");
      const elsewhere = document.createElement("input");
      document.body.append(elsewhere);
      fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());
      act(() => elsewhere.focus());
      await new Promise((resolve) => {
        setTimeout(resolve, 150);
      });
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([
        expect.objectContaining({ token, answered: false }),
      ]);
      expect(eventsOf("sessions.pendingInputFocus")).toEqual([]);
      expect(document.activeElement).toBe(elsewhere);
      elsewhere.remove();
    });

    it("doesn't ask for focus back when the viewer's focus is elsewhere as the sheet closes", async () => {
      const { eventsOf, allow, show, setCounts } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });

      await allow("p1");
      const token = await show("s1", "sess_1");
      await screen.findByTestId("space-pending-input-popover");
      const elsewhere = document.createElement("input");
      document.body.append(elsewhere);
      act(() => elsewhere.focus());

      // Answered elsewhere while the viewer types somewhere else: the frame is not asked for focus.
      setCounts({ local: { sess_1: 0 }, server: { sess_1: 0 } });
      await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());
      await waitFor(() => {
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ token, answered: true }),
        ]);
      });
      await new Promise((resolve) => {
        setTimeout(resolve, 150);
      });
      expect(eventsOf("sessions.pendingInputFocus")).toEqual([]);
      expect(document.activeElement).toBe(elsewhere);
      elsewhere.remove();
    });

    it("doesn't call a session answered when it only left the loaded rows", async () => {
      const { eventsOf, allow, show, setCounts } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      await allow("p1");
      const token = await show("s1", "sess_1");
      await screen.findByTestId("space-pending-input-popover");

      // Other sessions' activity pushes it out of the sidebar's window while it still waits.
      setCounts({ local: {}, server: {} });

      await waitFor(() => expect(eventsOf("sessions.pendingInputClosed")).toHaveLength(1));
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([
        expect.objectContaining({ token, answered: false }),
      ]);
      expect(eventsOf("sessions.pendingInput")).toEqual([
        expect.objectContaining({ items: [], answered: [] }),
      ]);
    });

    it("shows a prompt mirrored into a parent under either session it is listed for", async () => {
      const { allow, show, responseFor } = connectWithPendingInput({
        local: { parent: 1, child: 1 },
        server: { parent: 1, child: 1 },
      });
      await allow("p1");
      // Both sessions name the shared prompt's kind, though the Inbox lists it under one.
      expect(responseFor("p1")).toMatchObject({
        result: {
          items: expect.arrayContaining([
            expect.objectContaining({ sessionId: "parent", kind: "permission" }),
            expect.objectContaining({ sessionId: "child", kind: "permission" }),
          ]),
        },
      });
      // The Inbox lists the shared prompt once; each session's own card still shows it.
      const showsThePrompt = async (requestId: string, sessionId: string) => {
        await show(requestId, sessionId);
        const popover = await screen.findByTestId("space-pending-input-popover");
        await waitFor(() => expect(popover).toHaveTextContent("Deploy to staging?"));
        fireEvent.click(screen.getByRole("button", { name: "Close" }));
        await waitFor(() => expect(screen.queryByTestId("space-pending-input-popover")).toBeNull());
      };
      await showsThePrompt("s0", "parent");
      // Calls that act for the viewer are a second apart at least.
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 1_100);
        });
      });
      await showsThePrompt("s1", "child");
    });

    it("reports a child session whose prompt only its parent's row mirrors, and answers the child", async () => {
      // Only the parent is a sidebar row; its snapshot carries the child's prompt.
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [
          { ...PROMPT, params: { ...PROMPT.params, target_session_id: "child" } },
        ],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      const { allow, show, responseFor, eventsOf, setCounts } = connectWithPendingInput({
        local: { parent: 1 },
        server: { parent: 1 },
      });
      await allow("p1");
      await waitFor(() =>
        expect(responseFor("p1")).toMatchObject({
          result: {
            items: expect.arrayContaining([
              expect.objectContaining({ sessionId: "parent", kind: "permission" }),
              expect.objectContaining({ sessionId: "child", kind: "permission", count: 1 }),
            ]),
          },
        }),
      );
      const token = await show("s1", "child");
      expect(responseFor("s1")).toMatchObject({ ok: true });
      const popover = await screen.findByTestId("space-pending-input-popover");
      await waitFor(() => expect(popover).toHaveTextContent("Deploy to staging?"));
      await waitFor(() =>
        expect(within(popover).getByTestId("space-pending-input-cards")).toHaveAttribute(
          "data-armed",
        ),
      );
      fireEvent.click(
        await within(popover).findByRole("button", { name: /^(Accept|Approve|Allow)/ }),
      );
      // The answer goes to the session that owns the prompt, not the row that mirrors it.
      await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalled());
      expect(vi.mocked(sessionsApi.approve).mock.calls[0][0]).toBe("child");
      // Once the parent no longer mirrors it, the child counts as answered.
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      setCounts({ local: { parent: 0 }, server: { parent: 0 } });
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ token, answered: true }),
        ]),
      );

      // A mirrored child answered directly in its session or Inbox (without opening the space's
      // popover) is still reported as answered when its parent row clears.
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [
          { ...PROMPT, params: { ...PROMPT.params, target_session_id: "child_2" } },
        ],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      setCounts({ local: { parent: 1 }, server: { parent: 1 }, serverUpdatedAt: 1_700_000_500 });
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
          items: expect.arrayContaining([expect.objectContaining({ sessionId: "child_2" })]),
        }),
      );
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      setCounts({ local: { parent: 0 }, server: { parent: 0 }, serverUpdatedAt: 1_700_000_600 });
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
          items: [],
          answered: expect.arrayContaining(["child_2"]),
        }),
      );
    });

    it("keeps a mirrored child's card while its answer is in flight, and back after it fails", async () => {
      let rejectAnswer: (error: Error) => void = () => undefined;
      vi.mocked(sessionsApi.approve).mockReturnValue(
        new Promise((_resolve, reject) => {
          rejectAnswer = reject;
        }),
      );
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [
          { ...PROMPT, params: { ...PROMPT.params, target_session_id: "child" } },
        ],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      const { allow, show, responseFor, eventsOf, setCounts } = connectWithPendingInput({
        local: { parent: 1 },
        server: { parent: 1 },
      });
      await allow("p1");
      await waitFor(() =>
        expect(responseFor("p1")).toMatchObject({
          result: {
            items: expect.arrayContaining([expect.objectContaining({ sessionId: "child" })]),
          },
        }),
      );
      await show("s1", "child");
      const popover = await screen.findByTestId("space-pending-input-popover");
      await waitFor(() =>
        expect(within(popover).getByTestId("space-pending-input-cards")).toHaveAttribute(
          "data-armed",
        ),
      );
      fireEvent.click(
        await within(popover).findByRole("button", { name: /^(Accept|Approve|Allow)/ }),
      );
      await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalled());
      // The answer in flight drops the parent's local count; the server still counts it.
      setCounts({ local: { parent: 0 }, server: { parent: 1 } });
      await act(async () => {
        await Promise.resolve();
      });
      // The card stays on screen, showing the prompt rather than Loading.
      const inFlightPopover = screen.getByTestId("space-pending-input-popover");
      expect(inFlightPopover).toHaveTextContent("Deploy to staging?");
      expect(inFlightPopover).not.toHaveTextContent("Loading…");
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);

      await act(async () => {
        rejectAnswer(new Error("offline"));
        await Promise.resolve();
      });
      setCounts({ local: { parent: 1 }, server: { parent: 1 } });
      await waitFor(() =>
        expect(
          within(screen.getByTestId("space-pending-input-popover")).getByRole("button", {
            name: /^(Accept|Approve|Allow)/,
          }),
        ).toBeEnabled(),
      );
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);
    });

    it("keeps a mirrored child's card open while its parent's snapshot reloads or fails", async () => {
      const mirrored = { ...PROMPT, params: { ...PROMPT.params, target_session_id: "child" } };
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [mirrored],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      const { allow, show, eventsOf, responseFor, setCounts, queryClient } =
        connectWithPendingInput({
          local: { parent: 1 },
          server: { parent: 1 },
        });
      await allow("p1");
      await waitFor(() =>
        expect(responseFor("p1")).toMatchObject({
          result: {
            items: expect.arrayContaining([expect.objectContaining({ sessionId: "child" })]),
          },
        }),
      );
      await show("s1", "child");
      await screen.findByTestId("space-pending-input-popover");
      // The parent's replacement snapshot is held until the test settles it.
      const holdNextSnapshot = () => {
        let hold!: { resolve: (snapshot: unknown) => void; reject: (error: Error) => void };
        const pending = new Promise((resolve, reject) => {
          hold = { resolve, reject };
        });
        vi.mocked(sessionsApi.getSession).mockReturnValueOnce(
          pending as unknown as ReturnType<typeof sessionsApi.getSession>,
        );
        return hold;
      };
      const snapshotCalls = () => vi.mocked(sessionsApi.getSession).mock.calls.length;
      // No report to the frame has dropped the child.
      const reports = () =>
        (eventsOf("sessions.pendingInput") as unknown as { items: { sessionId: string }[] }[]).map(
          (event) => event.items.map((item) => item.sessionId),
        );

      // The parent changed while it still waits: its snapshot reloads, and hasn't answered yet.
      const reloading = holdNextSnapshot();
      const callsBeforeReload = snapshotCalls();
      setCounts({ local: { parent: 1 }, server: { parent: 1 }, serverUpdatedAt: 1_700_000_500 });
      await waitFor(() => expect(snapshotCalls()).toBe(callsBeforeReload + 1));
      expect(screen.getByTestId("space-pending-input-popover")).toHaveTextContent(
        "Deploy to staging?",
      );
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);
      expect(reports().every((ids) => ids.includes("child"))).toBe(true);
      reloading.resolve({ pendingElicitations: [mirrored] });

      // Nor does a reload that fails. The query retries once, so the retry fails too.
      const failing = holdNextSnapshot();
      vi.mocked(sessionsApi.getSession).mockRejectedValue(new Error("offline"));
      const callsBeforeFailure = snapshotCalls();
      setCounts({ local: { parent: 1 }, server: { parent: 1 }, serverUpdatedAt: 1_700_000_900 });
      await waitFor(() => expect(snapshotCalls()).toBe(callsBeforeFailure + 1));
      failing.reject(new Error("offline"));
      await waitFor(
        () =>
          expect(
            queryClient.getQueryState(["inbox-elicitations", "parent", 1, null, 1_700_000_900])
              ?.status,
          ).toBe("error"),
        { timeout: 3_000 },
      );
      expect(screen.getByTestId("space-pending-input-popover")).toHaveTextContent(
        "Deploy to staging?",
      );
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);
      expect(reports().every((ids) => ids.includes("child"))).toBe(true);

      // A loaded snapshot without the child's prompt answers it, and the report drops it.
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [PROMPT],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      setCounts({ local: { parent: 1 }, server: { parent: 1 }, serverUpdatedAt: 1_700_001_300 });
      await waitFor(() => expect(reports().at(-1)).toEqual(["parent"]));
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ answered: true }),
        ]),
      );
    });

    it("keeps the card open until the server confirms, and brings it back when the answer fails", async () => {
      let rejectAnswer: (error: Error) => void = () => undefined;
      vi.mocked(sessionsApi.approve).mockReturnValue(
        new Promise((_resolve, reject) => {
          rejectAnswer = reject;
        }),
      );
      const { eventsOf, allow, show, setCounts } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      await allow("p1");
      const token = await show("s1", "sess_1");
      const popover = await screen.findByTestId("space-pending-input-popover");

      // Its cards take answers once they've been on screen a moment.
      await waitFor(() =>
        expect(within(popover).getByTestId("space-pending-input-cards")).toHaveAttribute(
          "data-armed",
        ),
      );
      fireEvent.click(
        await within(popover).findByRole("button", { name: /^(Accept|Approve|Allow)/ }),
      );
      await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalled());
      // The answer in flight drops the local count; the server still counts it.
      setCounts({ local: { sess_1: 0 }, server: { sess_1: 1 } });
      await act(async () => {
        await Promise.resolve();
      });
      // The card stays on screen, showing the prompt rather than Loading, and the frame is not
      // told the session was answered while submission is still in flight.
      const inFlightPopover = screen.getByTestId("space-pending-input-popover");
      expect(inFlightPopover).toHaveTextContent("Deploy to staging?");
      expect(inFlightPopover).not.toHaveTextContent("Loading…");
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);
      expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
        items: [],
        answered: [],
      });

      await act(async () => {
        rejectAnswer(new Error("offline"));
        await Promise.resolve();
      });
      setCounts({ local: { sess_1: 1 }, server: { sess_1: 1 } });
      // The card comes back to be answered again, and the frame heard nothing closed or answered.
      await waitFor(() =>
        expect(
          within(screen.getByTestId("space-pending-input-popover")).getByRole("button", {
            name: /^(Accept|Approve|Allow)/,
          }),
        ).toBeEnabled(),
      );
      expect(eventsOf("sessions.pendingInputClosed")).toEqual([]);
      expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
        items: [expect.objectContaining({ sessionId: "sess_1" })],
        answered: [],
      });

      // Closed by the viewer before any answer landed: not answered.
      fireEvent.click(screen.getByRole("button", { name: "Close" }));
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputClosed")).toEqual([
          expect.objectContaining({ token, answered: false }),
        ]),
      );
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInputFocus")).toEqual([
          expect.objectContaining({ token }),
        ]),
      );

      // A later in-flight answer whose local list is already empty delivers answered once the
      // server confirms it.
      setCounts({ local: { sess_1: 0 }, server: { sess_1: 1 } });
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
          items: [],
          answered: [],
        }),
      );
      setCounts({ local: { sess_1: 0 }, server: { sess_1: 0 } });
      await waitFor(() =>
        expect(eventsOf("sessions.pendingInput").at(-1)).toMatchObject({
          items: [],
          answered: ["sess_1"],
        }),
      );
    });

    it("keeps a call waiting with no deadline while the viewer decides, then answers it", async () => {
      const { frame, call, responseFor } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      act(() => frame.focus());
      call(
        "s1",
        "sessions.v1.showPendingInput",
        { sessionId: "sess_1", rect: { x: 0, y: 0, width: 1, height: 1 } },
        100,
      );
      const allowButton = await screen.findByRole("button", { name: "Allow" });
      // Longer than the call's deadline (as short as the protocol allows here): the dialog holds it.
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 250);
        });
      });

      fireEvent.click(allowButton);
      await waitFor(() => expect(responseFor("s1")).toMatchObject({ ok: true }));
      expect(await screen.findByTestId("space-pending-input-popover")).toBeVisible();
    });

    it("answers a second read at once when the kinds already loaded", async () => {
      const { call, responseFor, allow } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      await allow("p1");
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        call("p2", "sessions.v1.pendingInput", {});
        await vi.advanceTimersByTimeAsync(100);
        expect(responseFor("p2")).toMatchObject({ ok: true });
      } finally {
        vi.useRealTimers();
      }
    });

    it("refuses to show a session that isn't waiting, or without a click in the space", async () => {
      const { call, responseFor, allow, show, setCounts } = connectWithPendingInput({
        local: { sess_1: 1 },
        server: { sess_1: 1 },
      });
      await allow("p1", {});

      call("s1", "sessions.v1.showPendingInput", {
        sessionId: "sess_1",
        rect: { x: 0, y: 0, width: 1, height: 1 },
      });
      await waitFor(() =>
        expect(responseFor("s1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );

      setCounts({ local: { sess_1: 0 }, server: { sess_1: 0 } });
      await show("s2", "sess_1");
      expect(responseFor("s2")).toMatchObject({ ok: false, error: { code: "NOT_FOUND" } });
      expect(screen.queryByTestId("space-pending-input-popover")).toBeNull();
    });
  });

  describe("on a surface that does not show it", () => {
    function onSurface(ticketsActive: boolean | undefined) {
      const element = (shown: boolean | undefined) => (
        <MemoryRouter>
          <SpaceFrame
            app={APP}
            content={CONTENT}
            onRevisionChanged={() => {}}
            ticketsActive={shown}
          />
        </MemoryRouter>
      );
      const view = render(element(ticketsActive));
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      const mount = mountOf(frame);
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mount });
      const port = FakeMessageChannel.created[0].port1;
      const sent = () =>
        port.postMessage.mock.calls.map(([message]) => message as Record<string, unknown>);
      const visibility = () =>
        sent()
          .filter((message) => message.event === "ui.visibility")
          .map((message) => message.hidden);
      return {
        sent,
        visibility,
        show: (shown: boolean) => view.rerender(element(shown)),
      };
    }

    it("tells the frame it is hidden while its surface does not show it, and shown again after", () => {
      const { sent, visibility, show } = onSurface(false);

      const init = sent().find((message) => message.kind === "init") as {
        context: { hidden?: boolean };
      };
      expect(init.context.hidden).toBe(true);
      // The bridge hears the same at connect, so the frame's polls wait while it is off screen.
      expect(visibility()).toEqual([true]);

      show(true);
      expect(visibility()).toEqual([true, false]);
      show(false);
      expect(visibility()).toEqual([true, false, true]);
    });

    it("leaves a frame whose caller does not say it is hidden on screen", () => {
      const { sent, visibility } = onSurface(undefined);

      const init = sent().find((message) => message.kind === "init") as {
        context: { hidden?: boolean };
      };
      expect(init.context.hidden).toBe(false);
      expect(visibility()).toEqual([]);
    });
  });

  describe("kept off screen by the frame cache", () => {
    const SESSIONS_CONTENT = { ...CONTENT, capabilities: ["data.read", "sessions.read"] };
    function parkable(
      options: { parked?: boolean; onStopped?: () => void; onStarted?: () => void } = {},
    ) {
      const element = (parked: boolean) => (
        <MemoryRouter>
          <SpaceFrame
            app={APP}
            content={SESSIONS_CONTENT}
            onRevisionChanged={() => {}}
            parked={parked}
            onStopped={options.onStopped}
            onStarted={options.onStarted}
          />
        </MemoryRouter>
      );
      const view = render(element(options.parked ?? false));
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      const mount = mountOf(frame);
      const connect = () => {
        greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mount });
        return FakeMessageChannel.created[0].port1;
      };
      const visibility = (port: FakePort) =>
        port.postMessage.mock.calls
          .map(([message]) => message as { event?: string; hidden?: boolean })
          .filter((message) => message.event === "ui.visibility")
          .map((message) => message.hidden);
      return {
        frame,
        frameWindow,
        mount,
        connect,
        visibility,
        park: (parked: boolean) => view.rerender(element(parked)),
      };
    }
    const connections = () => spaceCount(useSpaceRailRequest.getState().frameConnections, "app-1");

    it("makes the frame's polls wait while parked, and counts it as coming up when shown again", () => {
      const { connect, park, visibility, frame } = parkable();
      const port = connect();
      expect(connections()).toBe(1);

      park(true);
      expect(visibility(port)).toEqual([true]);
      // The same page, still loaded.
      expect(document.querySelector("iframe")).toBe(frame);
      expect(connections()).toBe(1);

      park(false);
      expect(visibility(port)).toEqual([true, false]);
      // A page waiting for this space's frame (an opening screen, a handoff) sees it come up.
      expect(connections()).toBe(2);
    });

    it("tells its keeper when its page connects, from when it can be kept", () => {
      const onStarted = vi.fn();
      const { connect } = parkable({ onStarted });
      expect(onStarted).not.toHaveBeenCalled();

      connect();

      expect(onStarted).toHaveBeenCalledTimes(1);
    });

    it("does not start a page that says hello while parked, and tells its keeper", () => {
      // Its first reads would be refused off screen, and nothing asks for them again.
      const onStopped = vi.fn();
      const onStarted = vi.fn();
      const { frameWindow, mount } = parkable({ parked: true, onStopped, onStarted });

      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mount });

      expect(FakeMessageChannel.created).toHaveLength(0);
      expect(connections()).toBe(0);
      expect(onStarted).not.toHaveBeenCalled();
      expect(onStopped).toHaveBeenCalledTimes(1);
    });

    it("keeps its question about the viewer's sessions off the page they went to, and asks on return", async () => {
      const { connect, park } = parkable();
      const port = connect();
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id: "r1",
              method: "sessions.v1.list",
              params: {},
              deadlineMs: 5_000,
            },
          }),
        );
      });
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();

      park(true);
      await waitFor(() =>
        expect(screen.queryByText("Let this space see your sessions?")).toBeNull(),
      );
      // Still undecided: nothing was answered for the viewer.
      expect(
        port.postMessage.mock.calls.some(
          ([message]) => (message as { kind?: string }).kind === "response",
        ),
      ).toBe(false);

      park(false);
      expect(await screen.findByText("Let this space see your sessions?")).toBeVisible();
    });

    it("does not open New session for an action whose session lookup ends after the viewer left", async () => {
      Object.defineProperty(navigator, "userActivation", {
        value: { isActive: true },
        configurable: true,
      });
      // Full screen, where a space with no session opens New session and its Create session menu.
      act(() => useSpaceRailRequest.setState({ fullScreenSpaceId: "app-1" }));
      let answerLookup: (response: Response) => void = () => {};
      const json = (body: unknown) =>
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      const fetchMock = vi.fn((url: RequestInfo | URL) =>
        String(url).endsWith("/actions")
          ? Promise.resolve(
              json({ id: "a1", version: "v1", value: { action: "run_card", params: {} } }),
            )
          : new Promise<Response>((resolve) => {
              answerLookup = resolve;
            }),
      );
      vi.stubGlobal("fetch", fetchMock);
      const editor = { ...APP, permissions: { ...APP.permissions, publish: true } };
      const element = (parked: boolean) => (
        <MemoryRouter>
          <SpaceFrame app={editor} content={CONTENT} onRevisionChanged={() => {}} parked={parked} />
        </MemoryRouter>
      );
      try {
        const view = render(element(false));
        const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
        const frameWindow = frame.contentWindow as Window;
        vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
        greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
        const port = FakeMessageChannel.created[0].port1;
        const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
        act(() => frame.focus());
        act(() => {
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id: "r1",
                method: "agent.v1.request",
                params: { action: "run_card", params: {} },
                deadlineMs: 5_000,
              },
            }),
          );
        });
        // Queued, and now looking for the viewer's space session.
        await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

        view.rerender(element(true));
        await act(async () => {
          answerLookup(json({ session_id: null, version: null }));
          await new Promise<void>((resolve) => {
            setTimeout(resolve, 0);
          });
        });

        // The request is queued for its session; nothing opens over the page the viewer went to.
        await waitFor(() =>
          expect(
            port.postMessage.mock.calls
              .map(([message]) => message as { id?: string; error?: { code: string } })
              .find((message) => message.id === "r1"),
          ).toMatchObject({ error: { code: "CANCELLED" } }),
        );
        expect(useSpaceRailRequest.getState().createSessionMenuRequested).toBe(false);
      } finally {
        Reflect.deleteProperty(navigator, "userActivation");
        forgetSpaceSessionStarts();
      }
    });

    it("tells its keeper when its page stops, so a stopped page is not kept", () => {
      const onStopped = vi.fn();
      const { connect, frameWindow, mount } = parkable({ onStopped });
      connect();
      expect(onStopped).not.toHaveBeenCalled();

      greet(frameWindow, { type: SPACE_LEAVING_MESSAGE_TYPE, ...mount });

      expect(onStopped).toHaveBeenCalledTimes(1);
    });

    it("tells its keeper when its page never connects", () => {
      vi.useFakeTimers();
      try {
        const onStopped = vi.fn();
        parkable({ onStopped });
        act(() => {
          vi.advanceTimersByTime(SPACE_LIMITS.connectTimeoutMs);
        });
        expect(onStopped).toHaveBeenCalledTimes(1);
      } finally {
        vi.useRealTimers();
      }
    });
  });

  it("stops a frame that announces it is leaving its page, before it goes", () => {
    const { frame } = renderFrame();
    const first = mountOf(frame());
    const frameWindow = frame().contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...first });

    greet(frameWindow, { type: SPACE_LEAVING_MESSAGE_TYPE, ...first });

    expect(FakeMessageChannel.created[0].port1.close).toHaveBeenCalled();
    expect(document.querySelector("iframe")).toBeNull();
    expect(
      screen.getByText("This space tried to leave its page, so Omnigent stopped it"),
    ).toBeInTheDocument();
  });

  // Fallback for a document that loads without the leave notice: stopped on its second load.
  it("tears down a frame that navigated and says so, then reloads it on request", () => {
    const { frame } = renderFrame();
    const first = mountOf(frame());
    const frameWindow = frame().contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...first });
    fireEvent.load(frame());

    // A second load is the space's document reloading or leaving its page.
    fireEvent.load(frame());

    const channel = FakeMessageChannel.created[0];
    expect(channel.port1.close).toHaveBeenCalled();
    expect(document.querySelector("iframe")).toBeNull();
    expect(
      screen.getByText("This space tried to leave its page, so Omnigent stopped it"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Reload space" }));
    const second = mountOf(frame());
    expect(second.nonce).not.toBe(first.nonce);
    const posted = vi
      .spyOn(frame().contentWindow as Window, "postMessage")
      .mockImplementation(() => {});
    // The old document's hello can't take over the new mount.
    greet(frame().contentWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...first });
    expect(posted).not.toHaveBeenCalled();
  });

  it("does not reload its document when the space is renamed", () => {
    const view = renderFrame();
    const frame = view.frame();
    const srcDocBefore = frame.getAttribute("srcdoc");

    view.rerender(
      <CapabilitiesProvider info="loading">
        <MemoryRouter>
          <SpaceFrame
            app={{ ...APP, name: "Renamed board" }}
            content={CONTENT}
            onRevisionChanged={() => {}}
          />
        </MemoryRouter>
      </CapabilitiesProvider>,
    );

    // Changing srcdoc reloads the document, and a reload counts as leaving the page.
    expect(view.frame().getAttribute("srcdoc")).toBe(srcDocBefore);
    expect(view.frame().getAttribute("title")).toBe("Space: Renamed board");
    expect(
      screen.queryByText("This space tried to leave its page, so Omnigent stopped it"),
    ).toBeNull();
  });

  describe("Reply on a selection", () => {
    afterEach(() => resetSpaceComposerDock());

    function selectInFrame(sessionId: string) {
      const view = render(
        <MemoryRouter>
          <SpaceFrame
            app={APP}
            content={CONTENT}
            onRevisionChanged={() => {}}
            sessionId={sessionId}
          />
        </MemoryRouter>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      let selections = 0;
      const select = (
        text: string,
        rect: { x: number; y: number; width: number; height: number },
      ) => {
        act(() => frame.focus());
        act(() =>
          onMessage(
            new MessageEvent("message", {
              data: {
                v: 1,
                kind: "request",
                id: `s${(selections += 1)}`,
                method: "ui.v1.selection",
                params: { selection: { text, rect, occurrence: 1 } },
                deadlineMs: 5_000,
              },
            }),
          ),
        );
      };
      select("Signups climbed", { x: 10, y: 10, width: 40, height: 12 });
      return { ...view, select };
    }

    it("says that a selection longer than 4,000 characters is quoted only up to that", () => {
      useSpaceRailRequest.setState({ fullScreenSpaceId: APP.id });
      const { select } = selectInFrame("conv_story");
      select("Short quote", { x: 10, y: 10, width: 40, height: 12 });
      expect(screen.queryByText(/quoted up to 4,000 characters/i)).toBeNull();

      select("y".repeat(4_000), { x: 10, y: 10, width: 40, height: 12 });
      expect(screen.getByText(/quoted up to 4,000 characters/i)).toBeInTheDocument();
    });

    it("opens the session's composer by the selection while the space fills the screen", async () => {
      useSpaceRailRequest.setState({ fullScreenSpaceId: APP.id });
      const { select } = selectInFrame("conv_story");
      // The actions render outside the frame, so a screen reader hears them from this live region.
      expect(screen.getByRole("status").textContent).toBe(
        "Text selected. Actions: Reply, Ask in side chat.",
      );

      fireEvent.click(screen.getByRole("button", { name: /Reply/ }));

      await waitFor(() =>
        expect(useSpaceComposerDock.getState()).toMatchObject({
          sessionId: "conv_story",
          spaceId: APP.id,
          open: true,
          anchor: { x: 10, y: 10, width: 40, height: 12 },
        }),
      );
      expect(useSpaceRailRequest.getState().exitFullScreen).toBeNull();
      expect(screen.getByTestId("space-composer-popover")).toBeInTheDocument();

      // A second Reply moves the composer to the new selection and adds its quote.
      select("702 weekly signups", { x: 300, y: 200, width: 60, height: 12 });
      fireEvent.click(screen.getByRole("button", { name: /Reply/ }));
      await waitFor(() =>
        expect(useSpaceComposerDock.getState().anchor).toEqual({
          x: 300,
          y: 200,
          width: 60,
          height: 12,
        }),
      );
      const apply = vi.fn((_quote: SpaceComposerQuote) => true);
      renderHook(() => useSpaceComposerQuotes("conv_story", apply));
      expect(apply.mock.calls.map(([quote]) => quote.text)).toEqual([
        expect.stringContaining("Signups climbed"),
        expect.stringContaining("702 weekly signups"),
      ]);
    });

    it("opens nothing over a project's Home once it is hidden while the Reply looks up the session", async () => {
      let answerLookup: (response: Response) => void = () => {};
      const lookups = vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            answerLookup = resolve;
          }),
      );
      vi.stubGlobal("fetch", lookups);
      const editor = { ...APP, permissions: { ...APP.permissions, publish: true } };
      const HostedComposer = () => <div data-testid="hosted-composer" />;
      const home = (shown: boolean) => (
        <MemoryRouter>
          <SpaceFrame
            app={editor}
            content={CONTENT}
            onRevisionChanged={() => {}}
            ticketsActive={shown}
            hostedComposer={HostedComposer}
          />
        </MemoryRouter>
      );
      const view = render(home(true));
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      const frameWindow = frame.contentWindow as Window;
      vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
      greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
      const port = FakeMessageChannel.created.at(-1)!.port1;
      const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
      act(() => frame.focus());
      act(() =>
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id: "s1",
              method: "ui.v1.selection",
              params: {
                selection: {
                  text: "Signups climbed",
                  rect: { x: 10, y: 10, width: 40, height: 12 },
                  occurrence: 1,
                },
              },
              deadlineMs: 5_000,
            },
          }),
        ),
      );
      fireEvent.click(screen.getByRole("button", { name: /Reply/ }));
      await waitFor(() => expect(lookups).toHaveBeenCalled());

      // The viewer goes to Board, and back, before the lookup answers.
      view.rerender(home(false));
      view.rerender(home(true));
      await act(async () => {
        answerLookup(
          new Response(JSON.stringify({ session_id: "conv_story", version: "v1" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(useSpaceComposerDock.getState().open).toBe(false);
      expect(screen.queryByTestId("hosted-composer")).toBeNull();
      const apply = vi.fn((_quote: SpaceComposerQuote) => true);
      renderHook(() => useSpaceComposerQuotes("conv_story", apply, "session_panel"));
      expect(apply).not.toHaveBeenCalled();
    });
  });
});

describe("app theme in an embedded app", () => {
  afterEach(() => {
    setEmbedRoot(null);
    setEmbedScopeRoot(null);
    document.body.replaceChildren();
  });

  it("reads the values and the scheme from the embedded roots, and reports a later change there", async () => {
    const scope = document.createElement("div");
    const inner = document.createElement("div");
    scope.append(inner);
    document.body.append(scope);
    setEmbedScopeRoot(scope);
    setEmbedRoot(inner);
    inner.style.setProperty("--background", "#0e0b19");

    expect(currentSpaceTheme().colorScheme).toBe("light");
    expect(currentSpaceTheme().tokens["--omni-bg"]).toBe("#0e0b19");

    const schemes: string[] = [];
    const stop = watchSpaceTheme(() => schemes.push(currentSpaceTheme().colorScheme));
    inner.classList.add("dark");
    await waitFor(() => expect(schemes).toEqual(["dark"]));
    expect(currentSpaceTheme().colorScheme).toBe("dark");
    stop();
  });

  it("reports a palette change on its own, with the scheme unchanged", async () => {
    const scope = document.createElement("div");
    const inner = document.createElement("div");
    scope.append(inner);
    document.body.append(scope);
    setEmbedScopeRoot(scope);
    setEmbedRoot(inner);
    inner.style.setProperty("--background", "#0e0b19");
    inner.classList.add("dark");

    const changes: string[] = [];
    const stop = watchSpaceTheme(() => changes.push(currentSpaceTheme().tokens["--omni-bg"] ?? ""));
    inner.style.setProperty("--background", "#1e1a2b");
    await waitFor(() => expect(changes).toEqual(["#1e1a2b"]));
    expect(currentSpaceTheme().colorScheme).toBe("dark");
    stop();
  });
});

describe("watchSpaceTheme", () => {
  const originalMatchMedia = window.matchMedia;
  afterEach(() => {
    window.matchMedia = originalMatchMedia;
  });

  it("reports a crossing of the mobile breakpoint and stops listening once stopped", () => {
    const listeners = new Set<() => void>();
    const query = {
      addEventListener: (_type: string, listener: () => void) => listeners.add(listener),
      removeEventListener: (_type: string, listener: () => void) => listeners.delete(listener),
    };
    const matchMedia = vi.fn().mockReturnValue(query);
    window.matchMedia = matchMedia as unknown as typeof window.matchMedia;
    const onChange = vi.fn();

    const stop = watchSpaceTheme(onChange);
    expect(matchMedia).toHaveBeenCalledWith(UI_FONT_SIZE_MOBILE_QUERY);
    for (const listener of listeners) listener();
    expect(onChange).toHaveBeenCalledTimes(1);

    stop();
    expect(listeners.size).toBe(0);
  });
});

describe("ticket read consent", () => {
  const HOME_PROJECT = { id: "project-1", name: "Payments" };
  const MANAGER_APP: Space = { ...APP, permissions: { ...APP.permissions, manage: true } };
  const PROMPT = "Let this space read this project’s tickets?";

  let now: number;
  beforeEach(() => {
    now = Date.now();
    vi.spyOn(Date, "now").mockImplementation(() => now);
    ticketRead.mockClear();
    vi.mocked(projectsApi.getProject).mockClear();
    vi.mocked(spaceApi.reportSpaceFrameError).mockClear();
    FakeMessageChannel.created = [];
    vi.stubGlobal("MessageChannel", FakeMessageChannel);
  });

  afterEach(() => vi.restoreAllMocks());

  function answerAfterArming(button: HTMLElement) {
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    fireEvent.click(button);
  }

  /** Answers the project read: a name for a project the viewer can see, else the HTTP status to refuse with. */
  function stubProjects(projects: Record<string, string | number>) {
    vi.mocked(projectsApi.getProject).mockImplementation(async (projectId: string) => {
      const entry = projects[projectId];
      if (typeof entry === "string") return { id: projectId, name: entry } as projectsApi.Project;
      throw new ApiError("Project not found", entry ?? 404, null);
    });
  }

  function connectTickets({
    app = MANAGER_APP,
    info = "loading",
    active = true,
    project = HOME_PROJECT,
    content = {},
  }: {
    app?: Space;
    info?: ServerInfo | "loading";
    active?: boolean;
    /** Null renders a space that is not any project's Home. */
    project?: { id: string; name: string } | null;
    content?: Partial<SpaceContent>;
  } = {}) {
    const frameWith = (homeShown: boolean, parked = false) => (
      <CapabilitiesProvider info={info}>
        <MemoryRouter>
          <SpaceFrame
            app={app}
            content={{ ...CONTENT, capabilities: ["data.read", "tickets.read"], ...content }}
            onRevisionChanged={() => {}}
            ticketsProject={project ?? undefined}
            ticketsViewerId="viewer@example.com"
            ticketsActive={homeShown}
            parked={parked}
          />
        </MemoryRouter>
      </CapabilitiesProvider>
    );
    const view = render(frameWith(active));
    const showHome = (homeShown: boolean) => view.rerender(frameWith(homeShown));
    const park = () => view.rerender(frameWith(active, true));
    const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
    const frameWindow = frame.contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame) });
    const port = FakeMessageChannel.created.at(-1)?.port1 as FakePort;
    const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
    const list = (id: string, params: Record<string, unknown> = {}) =>
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id,
              method: "tickets.v1.list",
              params,
              deadlineMs: 5_000,
            },
          }),
        );
      });
    const responseFor = (id: string) =>
      port.postMessage.mock.calls
        .map(
          ([message]) =>
            message as { kind: string; id: string; ok?: boolean; error?: { code: string } },
        )
        .find((message) => message.kind === "response" && message.id === id);
    // The frame gives up on a call, as the SDK does when its caller aborts.
    const cancel = (id: string) =>
      act(() => {
        onMessage(new MessageEvent("message", { data: { v: 1, kind: "cancel", id } }));
      });
    return { view, list, cancel, responseFor, showHome, park };
  }

  it("asks before the first ticket read even when the viewer manages the space, and Allow lasts for the page load", async () => {
    const { list, responseFor } = connectTickets();

    list("t1");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    // Nothing is read before the viewer answers.
    expect(ticketRead).not.toHaveBeenCalled();
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));

    list("t2");
    await waitFor(() => expect(responseFor("t2")).toMatchObject({ ok: true }));
    expect(ticketRead).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("does not ask again on a reload of the same revision, once allowed", async () => {
    const first = connectTickets();
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const second = connectTickets();
    second.list("t2");
    await waitFor(() => expect(second.responseFor("t2")).toMatchObject({ ok: true }));
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).toHaveBeenCalledTimes(2);
  });

  it("asks again in another project's Home, or for another viewer, than the one allowed", async () => {
    const first = connectTickets();
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const otherProject = connectTickets({ project: { id: "project-2", name: "Platform" } });
    otherProject.list("t2");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    otherProject.view.unmount();

    // The same username under another account registration is another viewer.
    const otherViewer = connectTickets({
      app: { ...MANAGER_APP, viewer_principal_id: "43" },
    });
    otherViewer.list("t3");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    // Only the first mount's read, under its own Allow, reached the reader.
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("asks again on the next page load after Ask again forgets the Allow", async () => {
    const first = connectTickets();
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    forgetSpaceConsentEverywhere("tickets", MANAGER_APP.viewer_principal_id!, MANAGER_APP.id);
    const second = connectTickets();
    second.list("t2");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    // Nothing is read before the viewer answers again.
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("asks on every page load when the server does not say who the viewer's account is", async () => {
    const olderServerApp = { ...MANAGER_APP, viewer_principal_id: undefined };
    const first = connectTickets({ app: olderServerApp });
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const second = connectTickets({ app: olderServerApp });
    second.list("t2");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("asks again after a reload that shows a new revision of a space the viewer doesn't own", async () => {
    const first = connectTickets();
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const second = connectTickets({ content: { revision_id: "rev-2" } });
    second.list("t2");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("still refuses a remembered Allow's reads while the project's Home is not on screen", async () => {
    const first = connectTickets();
    first.list("t1");
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const hidden = connectTickets({ active: false });
    hidden.list("t2");
    await waitFor(() =>
      expect(hidden.responseFor("t2")).toMatchObject({
        ok: false,
        error: { code: "UNAVAILABLE" },
      }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("refuses for the page load after Don't allow, without asking again", async () => {
    const { list, responseFor } = connectTickets();

    list("t1");
    await screen.findByText(PROMPT);
    answerAfterArming(screen.getByRole("button", { name: "Don’t allow" }));
    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      }),
    );
    expect(spaceApi.reportSpaceFrameError).toHaveBeenCalledWith("app-1", {
      category: "consent_declined",
      detail: "tickets_read",
    });

    list("t2");
    await waitFor(() =>
      expect(responseFor("t2")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).not.toHaveBeenCalled();
  });

  it("asks again after Not now, which only dismisses the prompt", async () => {
    const { list, responseFor } = connectTickets();

    list("t1");
    await screen.findByText(PROMPT);
    answerAfterArming(screen.getByRole("button", { name: "Not now" }));
    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "PERMISSION_DENIED" } }),
    );

    list("t2");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    expect(ticketRead).not.toHaveBeenCalled();
  });

  it("asks once for two first reads that arrive together", async () => {
    const { list, responseFor } = connectTickets();

    list("t1");
    list("t2");
    expect(await screen.findAllByText(PROMPT)).toHaveLength(1);
    expect(ticketRead).not.toHaveBeenCalled();
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));

    await waitFor(() => expect(responseFor("t2")).toMatchObject({ ok: true }));
    expect(responseFor("t1")).toMatchObject({ ok: true });
    expect(ticketRead).toHaveBeenCalledTimes(2);
  });

  it("refuses reads while the project's Home is not on screen, before any prompt", async () => {
    const { list, responseFor } = connectTickets({ active: false });

    list("t1");

    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({
        ok: false,
        error: { code: "UNAVAILABLE" },
      }),
    );
    expect(ticketRead).not.toHaveBeenCalled();
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("refuses reads from a frame kept running off screen, without a prompt", async () => {
    const { list, responseFor, park } = connectTickets();

    park();
    list("t1");

    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } }),
    );
    expect(ticketRead).not.toHaveBeenCalled();
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("hides the question while the viewer is away from Home, and asks it again on return", async () => {
    const { list, responseFor, showHome } = connectTickets();

    list("t1");
    expect(await screen.findByText(PROMPT)).toBeVisible();
    // Away from Home the question is not shown over the other tab; it returns with Home.
    showHome(false);
    await waitFor(() => expect(screen.queryByText(PROMPT)).toBeNull());
    showHome(true);
    expect(await screen.findByText(PROMPT)).toBeVisible();
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
  });
  it("reads a named project from a space that is not any project's Home, once the prompt names it and the viewer allows it", async () => {
    stubProjects({ "project-2": "Platform" });
    const { list, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(PROMPT)).toBeVisible();
    expect(dialog).toHaveTextContent("Platform");
    expect(ticketRead).not.toHaveBeenCalled();
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));

    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
    expect(projectsApi.getProject).toHaveBeenCalledWith("project-2", expect.any(AbortSignal));
    expect(ticketRead).toHaveBeenCalledWith(
      { projectId: "project-2", viewerId: "viewer@example.com" },
      // The project is the read's scope; the request itself names none.
      { kind: "list", limit: 20 },
      expect.any(AbortSignal),
    );
  });

  it("asks separately for each named project, and a refusal for one leaves the other allowed", async () => {
    stubProjects({ "project-2": "Platform", "project-3": "Billing" });
    const { list, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));

    list("t2", { projectId: "project-3" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("Billing");
    answerAfterArming(screen.getByRole("button", { name: "Don’t allow" }));
    await waitFor(() =>
      expect(responseFor("t2")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      }),
    );

    list("t3", { projectId: "project-2" });
    await waitFor(() => expect(responseFor("t3")).toMatchObject({ ok: true }));
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).toHaveBeenCalledTimes(2);
    expect(ticketRead).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ projectId: "project-2" }),
      expect.anything(),
      expect.anything(),
    );
    expect(ticketRead).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ projectId: "project-2" }),
      expect.anything(),
      expect.anything(),
    );
  });

  it.each([
    ["does not exist", 404],
    ["the viewer cannot see", 403],
  ])(
    "refuses a project that %s with the message of a declined prompt, without asking",
    async (_situation, status) => {
      stubProjects({ "project-4": status });
      const { list, responseFor } = connectTickets({ project: null });

      list("t1", { projectId: "project-4" });

      await waitFor(() =>
        expect(responseFor("t1")).toMatchObject({
          ok: false,
          error: {
            code: "PERMISSION_DENIED",
            message: "The viewer did not allow this space to read this project's tickets.",
          },
        }),
      );
      expect(screen.queryByText(PROMPT)).toBeNull();
      expect(ticketRead).not.toHaveBeenCalled();
    },
  );

  it("answers UNSUPPORTED for a call that names no project in a space that is not any project's Home", async () => {
    const { list, responseFor } = connectTickets({ project: null });

    list("t1");

    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "UNSUPPORTED" } }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).not.toHaveBeenCalled();
  });

  it("refuses a named project without a prompt while the space is parked off screen", async () => {
    stubProjects({ "project-2": "Platform" });
    const { list, responseFor, park } = connectTickets({ project: null });

    park();
    list("t1", { projectId: "project-2" });

    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).not.toHaveBeenCalled();
  });

  it("still waits for the Home tab before reading a named other project from a Home frame", async () => {
    stubProjects({ "project-2": "Platform" });
    const { list, responseFor } = connectTickets({ active: false });

    list("t1", { projectId: "project-2" });

    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } }),
    );
    expect(projectsApi.getProject).not.toHaveBeenCalled();
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("reads a Home frame's own project by its ID without a lookup, and names the Home project in the prompt", async () => {
    const { list, responseFor } = connectTickets();

    list("t1", { projectId: HOME_PROJECT.id });
    expect(await screen.findByRole("dialog")).toHaveTextContent(HOME_PROJECT.name);
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));

    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
    expect(projectsApi.getProject).not.toHaveBeenCalled();
  });

  it("asks the sixth named project of a page load without a prompt, and remembered Allows do not count", async () => {
    const names = ["project-a", "project-b", "project-c", "project-d", "project-e", "project-f"];
    stubProjects({
      ...Object.fromEntries(names.map((name) => [name, name.toUpperCase()])),
      "project-remembered": "Remembered",
    });
    rememberSpaceConsent({
      kind: "tickets",
      viewerId: MANAGER_APP.viewer_principal_id!,
      spaceId: MANAGER_APP.id,
      projectId: "project-remembered",
      revisionId: CONTENT.revision_id,
      ownsSpace: false,
      capabilities: [],
    });
    const { list, responseFor } = connectTickets({ project: null });

    // Each question is answered before the next one opens.
    await names.slice(0, 5).reduce<Promise<void>>(async (previous, name, index) => {
      await previous;
      list(`t${index}`, { projectId: name });
      answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
      await waitFor(() => expect(responseFor(`t${index}`)).toMatchObject({ ok: true }));
    }, Promise.resolve());

    list("sixth", { projectId: names[5] });
    await waitFor(() =>
      expect(responseFor("sixth")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
    // The limit comes before the lookup: the host never asked the server about the sixth.
    expect(projectsApi.getProject).not.toHaveBeenCalledWith(names[5], expect.anything());

    list("remembered", { projectId: "project-remembered" });
    await waitFor(() => expect(responseFor("remembered")).toMatchObject({ ok: true }));
    expect(screen.queryByText(PROMPT)).toBeNull();
    // A remembered Allow needs no prompt, so no name is looked up for it.
    expect(projectsApi.getProject).not.toHaveBeenCalledWith(
      "project-remembered",
      expect.anything(),
    );
  });

  /** Project lookups that finish only when the test says, in the order it chooses. */
  function deferProjects() {
    const finish = new Map<string, () => void>();
    vi.mocked(projectsApi.getProject).mockImplementation(
      (projectId: string) =>
        new Promise((resolve, reject) => {
          finish.set(projectId, () => {
            const name = { "project-2": "Platform", "project-3": "Billing" }[projectId];
            if (name === undefined) reject(new ApiError("Unavailable", 503, null));
            else resolve({ id: projectId, name } as projectsApi.Project);
          });
        }),
    );
    return async (projectId: string) => {
      await waitFor(() => expect(finish.has(projectId)).toBe(true));
      await act(async () => finish.get(projectId)!());
    };
  }

  it("opens one prompt at a time and queues the others in arrival order", async () => {
    const finishLookup = deferProjects();
    const { list, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    list("t2", { projectId: "project-3" });
    // The second project's name arrives first; its question still waits for the first one.
    await finishLookup("project-3");
    expect(screen.queryByText(PROMPT)).toBeNull();
    await finishLookup("project-2");
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Platform");
    expect(dialog).not.toHaveTextContent("Billing");
    expect(await screen.findAllByText(PROMPT)).toHaveLength(1);

    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Billing");
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t2")).toMatchObject({ ok: true }));
  });

  it("does not let the second click of a double-click answer the next question", async () => {
    stubProjects({ "project-2": "Platform", "project-3": "Billing" });
    const { list, responseFor } = connectTickets({ project: null });
    list("t1", { projectId: "project-2" });
    list("t2", { projectId: "project-3" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("Platform");
    // Long enough after the question appeared for a pointer press to count.
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;

    fireEvent.click(screen.getByRole("button", { name: "Allow" }), { detail: 1 });
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Billing");
    fireEvent.click(screen.getByRole("button", { name: "Allow" }), { detail: 2 });

    // The press landed on the new question too soon after it appeared: it stays unanswered.
    expect(screen.getByRole("dialog")).toHaveTextContent("Billing");
    expect(responseFor("t2")).toBeUndefined();

    // A slow double-click's second click comes later, but is still the second click.
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    fireEvent.click(screen.getByRole("button", { name: "Allow" }), { detail: 2 });
    expect(screen.getByRole("dialog")).toHaveTextContent("Billing");
    expect(responseFor("t2")).toBeUndefined();
    expect(ticketRead).toHaveBeenCalledTimes(1);
    // Nothing was allowed, or remembered, for the second project.
    expect(
      isSpaceConsentRemembered({
        kind: "tickets",
        viewerId: MANAGER_APP.viewer_principal_id!,
        spaceId: MANAGER_APP.id,
        projectId: "project-3",
        revisionId: CONTENT.revision_id,
        ownsSpace: false,
        capabilities: [],
      }),
    ).toBe(false);
  });

  it("drops a question whose call ended before it showed, even once its name is known", async () => {
    stubProjects({ "project-2": "Platform", "project-3": "Billing" });
    const { list, cancel, responseFor } = connectTickets({ project: null });
    list("t1", { projectId: "project-2" });
    list("t2", { projectId: "project-3" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("Platform");

    cancel("t2");
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t1")).toMatchObject({ ok: true }));
    await waitFor(() => expect(screen.queryByText(PROMPT)).toBeNull());
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("refuses a named project whose access ended after it was allowed, as a declined prompt", async () => {
    rememberSpaceConsent({
      kind: "tickets",
      viewerId: MANAGER_APP.viewer_principal_id!,
      spaceId: MANAGER_APP.id,
      projectId: "project-2",
      revisionId: CONTENT.revision_id,
      ownsSpace: false,
      capabilities: [],
    });
    ticketRead.mockRejectedValueOnce(new ApiError("Project not found", 404, null));
    const { list, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("reads nothing, looks nothing up and asks nothing while a space outside a Home is hidden", async () => {
    stubProjects({ "project-2": "Platform", "project-3": "Billing" });
    rememberSpaceConsent({
      kind: "tickets",
      viewerId: MANAGER_APP.viewer_principal_id!,
      spaceId: MANAGER_APP.id,
      projectId: "project-3",
      revisionId: CONTENT.revision_id,
      ownsSpace: false,
      capabilities: [],
    });
    // Its panel is closed: the space still runs, but is not on screen.
    const { list, responseFor } = connectTickets({ project: null, active: false });

    list("t1", { projectId: "project-2" });
    list("t2", { projectId: "project-3" });
    for (const id of ["t1", "t2"]) {
      // oxlint-disable-next-line no-await-in-loop -- each response is checked in turn
      await waitFor(() =>
        expect(responseFor(id)).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } }),
      );
    }
    expect(projectsApi.getProject).not.toHaveBeenCalled();
    expect(screen.queryByText(PROMPT)).toBeNull();
    expect(ticketRead).not.toHaveBeenCalled();
  });

  it("lets the next question show when the call ahead of it gives up while its lookup stalls", async () => {
    const finishLookup = deferProjects();
    const { list, cancel, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    list("t2", { projectId: "project-3" });
    await finishLookup("project-3");
    expect(screen.queryByText(PROMPT)).toBeNull();

    // The first lookup never answers; its caller gives up, and the second question shows.
    cancel("t1");
    expect(await screen.findByRole("dialog")).toHaveTextContent("Billing");
    answerAfterArming(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(responseFor("t2")).toMatchObject({ ok: true }));
    expect(ticketRead).toHaveBeenCalledTimes(1);
  });

  it("asks nothing when a project's name arrives after the page stopped", async () => {
    const finishLookup = deferProjects();
    const { list } = connectTickets({ project: null });
    list("t1", { projectId: "project-2" });

    const frame = () => document.querySelector("iframe") as HTMLIFrameElement;
    // Loads until the space's document leaves its page and the frame is stopped.
    while (frame() !== null) fireEvent.load(frame());
    expect(screen.getByRole("button", { name: "Reload space" })).toBeVisible();

    await finishLookup("project-2");
    expect(screen.queryByText(PROMPT)).toBeNull();
  });

  it("looks a project up again after a lookup that failed for another reason", async () => {
    let failures = 1;
    vi.mocked(projectsApi.getProject).mockImplementation(async (projectId: string) => {
      if (failures-- > 0) throw new ApiError("Unavailable", 503, null);
      return { id: projectId, name: "Platform" } as projectsApi.Project;
    });
    const { list, responseFor } = connectTickets({ project: null });

    list("t1", { projectId: "project-2" });
    await waitFor(() =>
      expect(responseFor("t1")).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } }),
    );
    expect(screen.queryByText(PROMPT)).toBeNull();

    list("t2", { projectId: "project-2" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("Platform");
    expect(projectsApi.getProject).toHaveBeenCalledTimes(2);
  });

  it("skips the prompt for a project allowed earlier, on a fresh mount, but not for another project", async () => {
    stubProjects({ "project-2": "Platform", "project-3": "Billing" });
    const first = connectTickets({ project: null });
    first.list("t1", { projectId: "project-2" });
    answerAfterArming(await screen.findByRole("button", { name: "Allow" }));
    await waitFor(() => expect(first.responseFor("t1")).toMatchObject({ ok: true }));
    first.view.unmount();

    const second = connectTickets({ project: null });
    second.list("t2", { projectId: "project-2" });
    await waitFor(() => expect(second.responseFor("t2")).toMatchObject({ ok: true }));
    expect(screen.queryByText(PROMPT)).toBeNull();

    second.list("t3", { projectId: "project-3" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("Billing");
    expect(ticketRead).toHaveBeenCalledTimes(2);
  });
});

describe("frame error reports and open timing", () => {
  const reported = () => vi.mocked(spaceApi.reportSpaceFrameError);

  beforeEach(() => {
    reported().mockClear();
    FakeMessageChannel.created = [];
    vi.stubGlobal("MessageChannel", FakeMessageChannel);
  });

  afterEach(() => {
    setOmnigentHostConfig({});
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  function renderWithCapabilities(capabilities: string[] = ["data.read"]) {
    const view = render(
      <CapabilitiesProvider info="loading">
        <MemoryRouter>
          <SpaceFrame
            app={APP}
            content={{ ...CONTENT, capabilities }}
            onRevisionChanged={() => {}}
          />
        </MemoryRouter>
      </CapabilitiesProvider>,
    );
    const frame = () => view.container.querySelector("iframe") as HTMLIFrameElement;
    const frameWindow = () => frame().contentWindow as Window;
    vi.spyOn(frameWindow(), "postMessage").mockImplementation(() => {});
    return { ...view, frame, frameWindow };
  }

  function report(frame: HTMLIFrameElement, body: Record<string, unknown>, nonce?: string) {
    const mount = mountOf(frame);
    greet(frame.contentWindow, {
      type: SPACE_REPORT_MESSAGE_TYPE,
      frameId: mount.frameId,
      nonce: nonce ?? mount.nonce,
      ...body,
    });
  }

  it("sends no report for a frame kept off screen", () => {
    const element = (parked: boolean) => (
      <CapabilitiesProvider info="loading">
        <MemoryRouter>
          <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} parked={parked} />
        </MemoryRouter>
      </CapabilitiesProvider>
    );
    const view = render(element(true));
    const frame = view.container.querySelector("iframe") as HTMLIFrameElement;

    report(frame, { category: "script_error", detail: "TypeError" });
    expect(reported()).not.toHaveBeenCalled();

    // Shown again, its reports go out as before.
    view.rerender(element(false));
    report(frame, { category: "script_error", detail: "TypeError" });
    expect(reported()).toHaveBeenCalledTimes(1);
  });

  it("sends a report from its own frame to the server, with only its enumerated values", () => {
    const { frame } = renderWithCapabilities();

    report(frame(), { category: "script_error", detail: "TypeError", stack: "at x:1" });

    expect(reported()).toHaveBeenCalledExactlyOnceWith("app-1", {
      category: "script_error",
      detail: "TypeError",
    });
  });

  it("drops a report with another mount's nonce, or values outside the enums", () => {
    const { frame } = renderWithCapabilities();

    report(frame(), { category: "script_error", detail: "TypeError" }, "other-nonce");
    report(frame(), { category: "free_text", detail: "x" });
    report(frame(), { category: "script_error", detail: "Something at https://x.test/a.js" });
    report(frame(), { category: "connect_timeout", detail: "late" });

    expect(reported()).not.toHaveBeenCalled();
  });

  it("sends one report per category and detail in each window, and stops at the mount's maximum", () => {
    vi.spyOn(Date, "now").mockReturnValue(1_000_000);
    const { frame } = renderWithCapabilities();

    report(frame(), { category: "script_error", detail: "Error" });
    report(frame(), { category: "script_error", detail: "Error" });
    expect(reported()).toHaveBeenCalledTimes(1);

    vi.mocked(Date.now).mockReturnValue(1_000_000 + FRAME_ERROR_THROTTLE_MS);
    report(frame(), { category: "script_error", detail: "Error" });
    expect(reported()).toHaveBeenCalledTimes(2);

    const details = ["TypeError", "ReferenceError", "SyntaxError", "RangeError", "other"];
    for (let round = 1; round <= 5; round += 1) {
      vi.mocked(Date.now).mockReturnValue(1_000_000 + FRAME_ERROR_THROTTLE_MS * (round + 1));
      for (const detail of details) report(frame(), { category: "script_error", detail });
    }
    expect(reported()).toHaveBeenCalledTimes(20);
  });

  it("reports a connect timeout when the frame's hello never arrives", () => {
    vi.useFakeTimers();
    const { frame } = renderWithCapabilities();

    act(() => {
      vi.advanceTimersByTime(SPACE_LIMITS.connectTimeoutMs);
    });

    expect(frame()).toBeInTheDocument();
    expect(reported()).toHaveBeenCalledExactlyOnceWith("app-1", { category: "connect_timeout" });
    // The frame never came up, so a space opened from a link in this tab stops waiting on it. A
    // failed start would end a handoff too, and a late hello still completes one.
    expect(spaceCount(useSpaceRailRequest.getState().frameTimeouts, "app-1")).toBe(1);
    expect(spaceCount(useSpaceRailRequest.getState().failedStarts, "app-1")).toBe(0);
  });

  it("does not report a connect timeout once the frame has said hello", () => {
    vi.useFakeTimers();
    const { frame, frameWindow } = renderWithCapabilities();
    greet(frameWindow(), { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame()) });

    act(() => {
      vi.advanceTimersByTime(SPACE_LIMITS.connectTimeoutMs);
    });

    expect(reported()).not.toHaveBeenCalled();
    expect(spaceCount(useSpaceRailRequest.getState().frameTimeouts, "app-1")).toBe(0);
  });

  it("reports a declined sessions read, and not an allowed one", async () => {
    const { frame, frameWindow } = renderWithCapabilities(["data.read", "sessions.read"]);
    greet(frameWindow(), { type: SPACE_HELLO_MESSAGE_TYPE, ...mountOf(frame()) });
    const port = FakeMessageChannel.created[0].port1;
    const onMessage = port.addEventListener.mock.calls[0][1] as (event: MessageEvent) => void;
    const list = (id: string) =>
      act(() => {
        onMessage(
          new MessageEvent("message", {
            data: {
              v: 1,
              kind: "request",
              id,
              method: "sessions.v1.list",
              params: {},
              deadlineMs: 5_000,
            },
          }),
        );
      });

    list("r1");
    const allow = await screen.findByRole("button", { name: "Allow" });
    expect(allow).toHaveAttribute("data-component-id", "spaces.sessions_access.allow");
    expect(screen.getByRole("button", { name: "Don’t allow" })).toHaveAttribute(
      "data-component-id",
      "spaces.sessions_access.decline",
    );
    const clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(Date.now() + SPACE_PENDING_INPUT_ARM_DELAY_MS);
    fireEvent.click(screen.getByRole("button", { name: "Don’t allow" }));
    clock.mockRestore();

    await waitFor(() =>
      expect(reported()).toHaveBeenCalledWith("app-1", {
        category: "consent_declined",
        detail: "sessions_read",
      }),
    );
    expect(reported()).toHaveBeenCalledTimes(1);
  });

  it("sends no report from a template preview's frame", () => {
    const view = render(
      <CapabilitiesProvider info="loading">
        <MemoryRouter>
          <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} preview />
        </MemoryRouter>
      </CapabilitiesProvider>,
    );
    const frame = view.container.querySelector("iframe") as HTMLIFrameElement;

    report(frame, { category: "script_error", detail: "TypeError" });

    expect(reported()).not.toHaveBeenCalled();
  });
});

describe("space push", () => {
  it("opens no push and posts no push events when the server names no owner key", () => {
    const { frame } = renderFrame();
    const frameWindow = frame().contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    const { frameId, nonce } = mountOf(frame());
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    const port = (FakeMessageChannel.created.at(-1) as FakeMessageChannel).port1;

    // Without a key the real subscription declines, so the frame polls exactly as before push.
    expect(vi.mocked(subscribeSpacePush).mock.results.at(-1)?.value).toBeNull();
    const pushEvents = port.postMessage.mock.calls.filter(([message]) =>
      String((message as { event?: string }).event ?? "").startsWith("space."),
    );
    expect(pushEvents).toEqual([]);
  });

  it("relays live state and pushed changes from the subscription to the frame's port", () => {
    const { frame } = renderFrame();
    const frameWindow = frame().contentWindow as Window;
    vi.spyOn(frameWindow, "postMessage").mockImplementation(() => {});
    const { frameId, nonce } = mountOf(frame());
    greet(frameWindow, { type: SPACE_HELLO_MESSAGE_TYPE, frameId, nonce });
    const port = (FakeMessageChannel.created.at(-1) as FakeMessageChannel).port1;
    const subscribed = vi.mocked(subscribeSpacePush).mock.calls.at(-1);
    expect(subscribed?.[0]).toBe("app-1");
    const listener = subscribed?.[2];
    if (!listener) throw new Error("the frame did not subscribe to push");

    act(() => listener.onLive(true));
    expect(port.postMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ event: "space.push", live: true }),
    );

    act(() =>
      listener.onFrame({ kind: "snapshot", collections: { cards: [{ id: "a", version: "2" }] } }),
    );
    expect(port.postMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({
        event: "space.snapshot",
        collections: { cards: [{ id: "a", version: "2" }] },
        partial: false,
      }),
    );
    // A reconciliation of one collection reaches the frame as partial, so its other watches stay.
    act(() =>
      listener.onFrame({
        kind: "snapshot",
        collections: { cards: [{ id: "a", version: "2" }] },
        partial: true,
      }),
    );
    expect(port.postMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ event: "space.snapshot", partial: true }),
    );

    const entries = { cards: [{ id: "a", version: "3", deleted: false }] };
    act(() => listener.onFrame({ kind: "changed", scope: "shared", changed: entries }));
    expect(port.postMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries,
      }),
    );

    act(() => listener.onFrame({ kind: "resync" }));
    expect(port.postMessage).toHaveBeenLastCalledWith(
      expect.objectContaining({ event: "space.changes", changed: [], resync: true }),
    );
  });
});
