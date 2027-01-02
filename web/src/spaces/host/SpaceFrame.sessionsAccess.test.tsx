// Guards that the space sessions-access prompt takes input the way the ticket-access prompt does.
import { MessageChannel } from "node:worker_threads";
import { startTransition, Suspense } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { SpaceFrame } from "./SpaceFrame";
import { SPACE_PENDING_INPUT_ARM_DELAY_MS } from "./SpacePendingInputPopover";
import { isSpaceConsentRemembered } from "./spaceConsentStore";
import { SPACE_HELLO_MESSAGE_TYPE } from "../sdk/spaceProtocol";
import type { Space, SpaceContent } from "../api/spaceApi";

const APP: Space = {
  id: "space-1",
  name: "Team board",
  owner_id: "owner@example.com",
  viewer_id: "viewer@example.com",
  viewer_principal_id: "viewer-1",
  published_revision: "rev-1",
  version: "v1",
  permissions: { read: true, write_data: true, publish: false, manage: false },
};
const CONTENT: SpaceContent = {
  revision_id: "rev-1",
  html: "<p>Team board</p>",
  sdk_version: 1,
  capabilities: ["sessions.read"],
};
let now: number;
const ports: MessagePort[] = [];

beforeEach(() => {
  now = 1_000_000;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  vi.stubGlobal("MessageChannel", MessageChannel);
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  ports.splice(0).forEach((port) => port.close());
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const heldRender = new Promise<void>(() => {});
function HoldRender({ held }: { held: boolean }) {
  if (held) throw heldRender;
  return null;
}

function connectSessions() {
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "https://example.com").pathname;
    if (path === "/v1/sessions") {
      reads.push(path);
      return Response.json({ data: [], has_more: false });
    }
    if (path.endsWith("/frame-errors")) return Response.json({});
    throw new Error(`Unexpected HTTP request: ${path}`);
  });
  const frameWith = (parked: boolean, held = false) => (
    <MemoryRouter>
      <Suspense fallback={null}>
        <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} parked={parked} />
        <HoldRender held={held} />
      </Suspense>
    </MemoryRouter>
  );
  const view = render(frameWith(false));
  const park = (parked: boolean, held = false) => {
    act(() => startTransition(() => view.rerender(frameWith(parked, held))));
  };
  const frame = view.container.querySelector("iframe")!;
  let peer: MessagePort | undefined;
  vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(
    (_data: unknown, target?: string | WindowPostMessageOptions, transfer?: Transferable[]) => {
      peer = (transfer ?? (typeof target === "object" ? target.transfer : []))?.[0] as MessagePort;
    },
  );
  const srcdoc = frame.getAttribute("srcdoc")!;
  act(() => {
    window.dispatchEvent(
      new MessageEvent("message", {
        source: frame.contentWindow,
        data: {
          type: SPACE_HELLO_MESSAGE_TYPE,
          frameId: /data-frame-id="([^"]+)"/.exec(srcdoc)![1],
          nonce: /data-nonce="([^"]+)"/.exec(srcdoc)![1],
        },
      }),
    );
  });
  expect(peer).toBeDefined();
  const port = peer!;
  ports.push(port);
  const responses: { kind: string; id: string; ok?: boolean }[] = [];
  port.addEventListener("message", (event: MessageEvent) => responses.push(event.data));
  port.start();
  const list = (id: string) =>
    port.postMessage({
      v: 1,
      kind: "request",
      id,
      method: "sessions.v1.list",
      params: {},
      deadlineMs: 60_000,
    });
  const response = (id: string) =>
    responses.find((item) => item.kind === "response" && item.id === id);
  return { list, reads, response, park };
}

const allow = () => screen.getByRole("button", { name: "Allow" });
const notNow = () => screen.getByRole("button", { name: "Not now" });
const remembered = () =>
  isSpaceConsentRemembered({
    kind: "sessions",
    viewerId: "viewer-1",
    spaceId: APP.id,
    revisionId: CONTENT.revision_id,
    ownsSpace: false,
    capabilities: CONTENT.capabilities,
  });

it.each(["Allow", "Don’t allow"])(
  "ignores the second click of a multi-click on %s",
  async (answer) => {
    const { list, response, reads } = connectSessions();
    const opener = document.createElement("button");
    opener.addEventListener("click", () => list("first"), { once: true });
    fireEvent.click(opener, { detail: 1 });
    await screen.findByRole("dialog");
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: answer }), { detail: 2 }),
    );
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(response("first")).toBeUndefined();
    expect(reads).toEqual([]);
    fireEvent.click(allow(), { detail: 1 });
    await waitFor(() => expect(response("first")).toMatchObject({ ok: true }));
  },
);

it("ignores answers until the prompt is armed, then remembers Allow", async () => {
  const { list, response, reads } = connectSessions();
  list("first");
  await screen.findByRole("dialog");
  expect(screen.getByRole("button", { name: "Don’t allow" })).toHaveFocus();
  await act(async () => {
    fireEvent.click(allow(), { detail: 1 });
    fireEvent.click(screen.getByRole("button", { name: "Don’t allow" }), { detail: 1 });
  });
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(response("first")).toBeUndefined();
  expect(reads).toEqual([]);
  expect(remembered()).toBe(false);
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(allow(), { detail: 1 });
  await waitFor(() => expect(response("first")).toMatchObject({ ok: true }));
  expect(reads).toEqual(["/v1/sessions"]);
  expect(remembered()).toBe(true);
});

it.each(["Not now", "Escape", "overlay"])(
  "keeps the next prompt open after a repeated %s",
  async (input) => {
    const { list, response, reads } = connectSessions();
    list("first");
    await screen.findByRole("dialog");
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    fireEvent.click(notNow(), { detail: 1 });
    await waitFor(() => expect(response("first")).toMatchObject({ ok: false }));
    list("next");
    await screen.findByRole("dialog");
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    await act(async () => {
      if (input === "Escape")
        fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape", repeat: true });
      else if (input === "Not now") fireEvent.click(notNow(), { detail: 2 });
      else {
        const overlay = document.querySelector('[data-slot="dialog-overlay"]')!;
        fireEvent.pointerDown(overlay, { button: 0, pointerType: "mouse", isPrimary: true });
        fireEvent.click(overlay, { detail: 2 });
      }
    });
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(response("next")).toBeUndefined();
    expect(reads).toEqual([]);
    fireEvent.click(allow(), { detail: 1 });
    await waitFor(() => expect(response("next")).toMatchObject({ ok: true }));
  },
);

it.each(["Escape", "Not now", "overlay"])("ignores %s until the prompt is armed", async (input) => {
  const { list, response, reads } = connectSessions();
  list("first");
  await screen.findByRole("dialog");
  const overlay = () => document.querySelector('[data-slot="dialog-overlay"]')!;
  const dismiss = () => {
    if (input === "Escape") fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    else if (input === "Not now") fireEvent.click(notNow(), { detail: 1 });
    else fireEvent.click(overlay(), { detail: 1 });
  };
  await act(async () => dismiss());
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(response("first")).toBeUndefined();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  dismiss();
  await waitFor(() => expect(response("first")).toMatchObject({ ok: false }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(reads).toEqual([]);
});

it("ignores input on a prompt that was just dismissed", async () => {
  const { list, response } = connectSessions();
  list("first");
  await screen.findByRole("dialog");
  const outgoingAllow = allow();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  act(() => {
    fireEvent.click(notNow(), { detail: 1 });
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    fireEvent.click(outgoingAllow, { detail: 1 });
  });
  await waitFor(() => expect(response("first")).toMatchObject({ ok: false }));
  expect(remembered()).toBe(false);
  list("next");
  await screen.findByRole("dialog");
  expect(response("next")).toBeUndefined();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(allow(), { detail: 1 });
  await waitFor(() => expect(response("next")).toMatchObject({ ok: true }));
});

it("re-arms a prompt that shows again after the frame was parked", async () => {
  const { list, response, reads, park } = connectSessions();
  list("first");
  await screen.findByRole("dialog");
  const outgoingAllow = allow();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  // Keep the outgoing dialog mounted while the parked render waits to commit.
  park(true, true);
  await act(async () => fireEvent.click(outgoingAllow, { detail: 1 }));
  expect(response("first")).toBeUndefined();
  expect(remembered()).toBe(false);
  park(true);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(response("first")).toBeUndefined();
  expect(remembered()).toBe(false);
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  park(false);
  await act(async () => fireEvent.click(allow(), { detail: 1 }));
  expect(reads).toEqual([]);
  expect(response("first")).toBeUndefined();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(allow(), { detail: 1 });
  await waitFor(() => expect(response("first")).toMatchObject({ ok: true }));
});
