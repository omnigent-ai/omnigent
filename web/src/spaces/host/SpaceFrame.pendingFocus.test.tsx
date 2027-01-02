// Guards the escaped Answer-focus race and preserves focus moved elsewhere before the redraw.
import { createContext, runInContext } from "node:vm";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { SidebarDataContext } from "@/hooks/useSidebarData";
import { SpaceFrame } from "./SpaceFrame";
import { SPACE_PENDING_INPUT_ARM_DELAY_MS } from "./SpacePendingInputPopover";
import { buildOmnigentSdkBootstrapScript } from "../sdk/omnigentSdkRuntimeSource";
import { WHERE_WAS_I_HTML } from "../templates/whereWasITemplate";
import type { Space } from "../api/spaceApi";

const inboxRow = {
  id: "question-session",
  title: "Pick the export format",
  updated_at: 1_700_000_000,
  created_at: 1_700_000_000,
  pending_elicitations_count: 1,
};
const sidebarData = { inboxRows: [inboxRow], serverInboxRows: [inboxRow] } as never;

class MessagePortBoundary {
  peer: MessagePortBoundary | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  listeners = new Set<(event: { data: unknown }) => void>();
  closed = false;

  postMessage(data: unknown) {
    const delivered = structuredClone(data);
    void Promise.resolve().then(() => {
      if (this.peer?.closed) return;
      this.peer?.onmessage?.({ data: delivered });
      this.peer?.listeners.forEach((listener) => listener({ data: delivered }));
    });
  }

  addEventListener(type: string, listener: (event: { data: unknown }) => void) {
    if (type === "message") this.listeners.add(listener);
  }

  removeEventListener(type: string, listener: (event: { data: unknown }) => void) {
    if (type === "message") this.listeners.delete(listener);
  }

  start() {}

  close() {
    this.closed = true;
  }
}

class MessageChannelBoundary {
  port1 = new MessagePortBoundary();
  port2 = new MessagePortBoundary();

  constructor() {
    this.port1.peer = this.port2;
    this.port2.peer = this.port1;
  }
}

afterEach(() => {
  cleanup();
  // An Allow is remembered in the browser; each case starts without one.
  window.localStorage.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "userActivation");
});

it.each(["redraw-first", "focus-first", "focus-moved", "host-focus-moved"])(
  "returns focus to the current Answer trigger with %s delivery",
  async (order) => {
    vi.useFakeTimers({
      toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"],
    });
    vi.stubGlobal("MessageChannel", MessageChannelBoundary);
    Object.defineProperty(navigator, "userActivation", {
      value: { isActive: true },
      configurable: true,
    });
    const prompt = {
      elicitation_id: "question-1",
      params: { message: "Which export format?", mode: "form", requested_schema: {} },
    };
    const scan = {
      scanned_at: new Date().toISOString(),
      window_days: 3,
      sessions_read: 1,
      headline: "One change in flight",
      tasks: [
        {
          id: "export",
          title: "Export to Parquet",
          summary: "Adds an export format.",
          state: "active",
          stage: "pre_pr",
          session_ids: ["question-session"],
        },
      ],
      sessions: [{ id: "question-session", title: "Pick the export format", status: "idle" }],
      next_up: [],
      done: [],
      learned: [],
    };
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      let body: unknown;
      if (url.endsWith("/rpc")) {
        const request = JSON.parse(String(init?.body));
        if (request.method === "data.v1.list") {
          body = {
            result: {
              items:
                request.params.collection === "radar"
                  ? [{ id: "current", version: "v1", value: scan }]
                  : [],
              next_cursor: null,
            },
          };
        } else if (request.method === "data.v1.changes") {
          body = { result: { cursor: "cursor-1", changed: [], resync: false, more: false } };
        } else {
          body = { result: { id: "report", version: "v1", value: request.params.value } };
        }
      } else if (url.includes("/v1/sessions?")) {
        body = {
          data: [{ id: "question-session", title: "Pick the export format", status: "idle" }],
        };
      } else if (url.split("?")[0]!.endsWith("/v1/sessions/question-session")) {
        body = {
          id: "question-session",
          title: "Pick the export format",
          status: "idle",
          labels: {},
          pending_elicitations: [prompt],
        };
      } else if (url.includes("/actions/progress")) {
        body = { items: [] };
      } else {
        throw new Error(`Unexpected HTTP request: ${url}`);
      }
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    const app: Space = {
      id: "focus-regression",
      name: "Where was I?",
      owner_id: "owner@example.test",
      viewer_id: "owner@example.test",
      viewer_principal_id: "viewer-1",
      published_revision: "revision-1",
      version: "v1",
      permissions: { read: true, write_data: true, publish: false, manage: false },
    };
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={queryClient}>
        <SidebarDataContext.Provider value={sidebarData}>
          <MemoryRouter>
            <SpaceFrame
              app={app}
              content={{
                revision_id: "revision-1",
                html: WHERE_WAS_I_HTML,
                sdk_version: 1,
                capabilities: ["data.read", "data.write", "sessions.read"],
              }}
              onRevisionChanged={() => {}}
            />
            <button type="button">Outside space</button>
          </MemoryRouter>
        </SidebarDataContext.Provider>
      </QueryClientProvider>,
    );
    const outer = view.container.querySelector("iframe")!;
    outer.contentDocument!.body.innerHTML = '<iframe sandbox="allow-scripts"></iframe>';
    const inner = outer.contentDocument!.querySelector("iframe")!;
    const spaceDocument = inner.contentDocument!;
    const body = WHERE_WAS_I_HTML.split("<body>")[1].split("</body>")[0];
    const scripts = [...body.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)].map(
      (match) => match[1],
    );
    spaceDocument.body.innerHTML = body.replace(/<script[^>]*>[\s\S]*?<\/script>/g, "");
    const animationFrames: FrameRequestCallback[] = [];
    const windowEvents = new EventTarget();
    const parent = {
      postMessage(data: unknown) {
        window.dispatchEvent(new MessageEvent("message", { source: outer.contentWindow, data }));
      },
    };
    const context = createContext({
      document: spaceDocument,
      parent,
      addEventListener: windowEvents.addEventListener.bind(windowEvents),
      removeEventListener: windowEvents.removeEventListener.bind(windowEvents),
      setTimeout,
      clearTimeout,
      setInterval,
      clearInterval,
      requestAnimationFrame: (callback: FrameRequestCallback) => animationFrames.push(callback),
      MutationObserver,
      AbortController,
      crypto,
      TextEncoder,
      Uint8Array,
      Date,
      Promise,
      console,
    });
    context.window = context;
    const srcdoc = outer.getAttribute("srcdoc")!;
    const frameId = /data-frame-id="([^"]+)"/.exec(srcdoc)![1];
    const nonce = /data-nonce="([^"]+)"/.exec(srcdoc)![1];
    vi.spyOn(outer.contentWindow!, "postMessage").mockImplementation(
      (data: unknown, target?: string | WindowPostMessageOptions, transfer?: Transferable[]) => {
        const event = new Event("message");
        const ports = transfer ?? (typeof target === "object" ? target.transfer : []);
        Object.assign(event, { source: parent, data, ports });
        windowEvents.dispatchEvent(event);
      },
    );
    const settle = async () => {
      await act(async () => {
        let settled = Promise.resolve();
        for (let tick = 0; tick < 50; tick += 1) settled = settled.then(() => {});
        await settled;
      });
    };
    const redraw = async () => {
      const queued = animationFrames.splice(0);
      await act(async () => {
        for (const callback of queued) callback(performance.now());
      });
      await settle();
    };
    await act(async () => {
      runInContext(buildOmnigentSdkBootstrapScript({ frameId, nonce }), context);
      for (const script of scripts) runInContext(script, context);
    });
    await settle();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    await redraw();
    expect(spaceDocument.body).toHaveTextContent("Pick the export format");
    fireEvent.click(spaceDocument.getElementById("live")!);
    await settle();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SPACE_PENDING_INPUT_ARM_DELAY_MS);
    });
    fireEvent.click(screen.getByRole("button", { name: /^Allow$/ }));
    await settle();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    await settle();
    await redraw();
    const answer = () => spaceDocument.querySelector<HTMLButtonElement>(".tl-session .answer")!;
    expect(answer()).not.toBeNull();
    const beforeEscape = answer();
    await act(async () => {
      outer.focus();
      beforeEscape.focus();
      fireEvent.click(beforeEscape);
    });
    await settle();
    const popover = screen.getByTestId("space-pending-input-popover");
    expect(document.activeElement).toBe(popover);
    fireEvent.keyDown(popover, { key: "Escape" });
    await settle();
    expect(screen.queryByTestId("space-pending-input-popover")).toBeNull();
    expect(animationFrames.length).toBeGreaterThan(0);
    expect(document.activeElement).toBe(outer);
    Object.defineProperty(spaceDocument, "elementFromPoint", { value: answer, configurable: true });
    if (order === "redraw-first") await redraw();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(spaceDocument.activeElement === answer()).toBe(true);
    const otherDocument = order === "host-focus-moved" ? document : spaceDocument;
    const otherControl =
      order === "host-focus-moved"
        ? screen.getByRole("button", { name: "Outside space" })
        : spaceDocument.getElementById("live")!;
    if (order.endsWith("focus-moved")) otherControl.focus();
    if (order !== "redraw-first") await redraw();
    expect(beforeEscape.isConnected).toBe(false);
    expect(answer()).not.toBe(beforeEscape);
    if (order.endsWith("focus-moved")) {
      expect(otherDocument.activeElement === otherControl).toBe(true);
    } else {
      expect(spaceDocument.activeElement === answer()).toBe(true);
    }
    view.unmount();
    queryClient.clear();
  },
);
