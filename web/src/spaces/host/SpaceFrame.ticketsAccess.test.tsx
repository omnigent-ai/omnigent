// Guards that the space ticket-access prompt answers only the visible request.
import { MessageChannel } from "node:worker_threads";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { SpaceFrame } from "./SpaceFrame";
import { SPACE_PENDING_INPUT_ARM_DELAY_MS } from "./SpacePendingInputPopover";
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
  capabilities: ["tickets.read"],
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

async function connectTickets() {
  const reads: string[] = [];
  const lookups = new Map<string, (name: string) => void>();
  // HTTP is the boundary: project lookup and ticket reads use their real clients.
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "https://example.com").pathname;
    const project = /^\/v1\/projects\/([^/]+)$/.exec(path)?.[1];
    if (project) {
      return new Promise<Response>((resolve) => {
        lookups.set(project, (name) => resolve(Response.json({ id: project, name })));
      });
    }
    const tickets = /^\/v1\/projects\/([^/]+)\/tickets$/.exec(path)?.[1];
    if (tickets) {
      reads.push(tickets);
      return Response.json({ data: [], next_cursor: null });
    }
    if (path.endsWith("/frame-errors")) return Response.json({});
    throw new Error(`Unexpected HTTP request: ${path}`);
  });
  const frameWith = (active: boolean) => (
    <MemoryRouter>
      <SpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} ticketsActive={active} />
    </MemoryRouter>
  );
  const view = render(frameWith(true));
  const show = (active: boolean) => view.rerender(frameWith(active));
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
  const list = (projectId: string) => {
    port.postMessage({
      v: 1,
      kind: "request",
      id: projectId,
      method: "tickets.v1.list",
      params: { projectId },
      deadlineMs: 60_000,
    });
  };
  const name = async (id: string, projectName: string) => {
    await waitFor(() => expect(lookups.has(id)).toBe(true));
    await act(async () => lookups.get(id)!(projectName));
  };
  const response = (id: string) =>
    responses.find((item) => item.kind === "response" && item.id === id);
  const lookupStarted = (id: string) => waitFor(() => expect(lookups.has(id)).toBe(true));
  return { list, name, reads, response, lookupStarted, show };
}

it.each(["Allow", "Not now", "Escape", "overlay"])(
  "answers only the visible request when stale %s input arrives before the next project is named",
  async (input) => {
    const { list, name, reads, response, lookupStarted } = await connectTickets();
    list("project-a");
    await name("project-a", "Project A");
    expect(screen.getByRole("dialog")).toHaveTextContent("Project A");
    list("project-b");
    await lookupStarted("project-b");
    const allow = screen.getByRole("button", { name: "Allow" });
    const dialog = screen.getByRole("dialog");
    const target = ["Escape", "overlay"].includes(input)
      ? dialog
      : screen.getByRole("button", { name: input });
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    // Keep the old DOM until both events finish, as during an outgoing dialog's animation.
    act(() => {
      fireEvent.click(allow, { detail: 1 });
      now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
      if (input === "Escape") fireEvent.keyDown(dialog, { key: "Escape" });
      else if (input === "overlay") {
        const overlay = document.querySelector('[data-slot="dialog-overlay"]')!;
        fireEvent.pointerDown(overlay, { button: 0, pointerType: "mouse", isPrimary: true });
        fireEvent.click(overlay, { detail: 1 });
      } else fireEvent.click(target, { detail: 1 });
    });
    await waitFor(() => expect(response("project-a")).toMatchObject({ ok: true }));
    expect(reads).toEqual(["project-a"]);
    expect(response("project-b")).toBeUndefined();
    await name("project-b", "Project B");
    expect(await screen.findByRole("dialog")).toHaveTextContent("Project B");
    const nextAllow = screen.getByRole("button", { name: "Allow" });
    await act(async () => fireEvent.click(nextAllow, { detail: 1 }));
    expect(reads).toEqual(["project-a"]);
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    fireEvent.click(nextAllow, { detail: 1 });
    await waitFor(() => expect(response("project-b")).toMatchObject({ ok: true }));
    expect(reads).toEqual(["project-a", "project-b"]);
  },
);

it.each(["{Enter}", " "])(
  "arms keyboard %s answers only after the visible request's delay",
  async (key) => {
    const { list, name, reads, response } = await connectTickets();
    list("project-a");
    await name("project-a", "Project A");
    const user = userEvent.setup();
    screen.getByRole("button", { name: "Allow" }).focus();
    await user.keyboard(key);
    expect(reads).toEqual([]);
    expect(response("project-a")).toBeUndefined();
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    await user.keyboard(key);
    await waitFor(() => expect(response("project-a")).toMatchObject({ ok: true }));
    expect(reads).toEqual(["project-a"]);
  },
);

it("re-arms the visible request when it returns after being hidden", async () => {
  const { list, name, reads, response, show } = await connectTickets();
  list("project-a");
  await name("project-a", "Project A");
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  show(false);
  expect(screen.queryByRole("dialog")).toBeNull();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  show(true);
  const allow = screen.getByRole("button", { name: "Allow" });
  await act(async () => fireEvent.click(allow, { detail: 1 }));
  expect(reads).toEqual([]);
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(allow, { detail: 1 });
  await waitFor(() => expect(response("project-a")).toMatchObject({ ok: true }));
});

it("arms the queued visible request afresh after allowing the previous project", async () => {
  const { list, name, reads, response } = await connectTickets();
  list("project-a");
  await name("project-a", "Project A");
  list("project-b");
  await name("project-b", "Project B");
  expect(screen.getByRole("dialog")).toHaveTextContent("Project A");
  expect(screen.getByRole("dialog")).not.toHaveTextContent("Project B");
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(screen.getByRole("button", { name: "Allow" }), { detail: 1 });
  await waitFor(() => expect(response("project-a")).toMatchObject({ ok: true }));
  expect(screen.getByRole("dialog")).toHaveTextContent("Project B");
  const allow = screen.getByRole("button", { name: "Allow" });
  await act(async () => fireEvent.click(allow, { detail: 1 }));
  expect(reads).toEqual(["project-a"]);
  expect(response("project-b")).toBeUndefined();
  now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
  fireEvent.click(allow, { detail: 1 });
  await waitFor(() => expect(response("project-b")).toMatchObject({ ok: true }));
  expect(reads).toEqual(["project-a", "project-b"]);
});

it.each(["Not now", "Escape", "overlay"])(
  "ignores repeated %s dismissal input after the next request is armed",
  async (input) => {
    const { list, name, reads, response } = await connectTickets();
    list("project-a");
    await name("project-a", "Project A");
    list("project-b");
    await name("project-b", "Project B");
    const dismiss = (repeated: boolean) => {
      if (input === "Escape") {
        fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape", repeat: repeated });
      } else if (input === "overlay") {
        const overlay = document.querySelector('[data-slot="dialog-overlay"]')!;
        fireEvent.pointerDown(overlay, { button: 0, pointerType: "mouse", isPrimary: true });
        fireEvent.click(overlay, { detail: repeated ? 2 : 1 });
      } else {
        fireEvent.click(screen.getByRole("button", { name: "Not now" }), {
          detail: repeated ? 2 : 1,
        });
      }
    };
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    dismiss(false);
    await waitFor(() => expect(response("project-a")).toMatchObject({ ok: false }));
    expect(screen.getByRole("dialog")).toHaveTextContent("Project B");
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    await act(async () => dismiss(true));
    expect(screen.getByRole("dialog")).toHaveTextContent("Project B");
    expect(response("project-b")).toBeUndefined();
    expect(reads).toEqual([]);
    dismiss(false);
    await waitFor(() => expect(response("project-b")).toMatchObject({ ok: false }));
  },
);

it.each(["Escape", "Not now"])(
  "waits for the visible request to arm before dismissing with %s",
  async (input) => {
    const { list, name, reads, response } = await connectTickets();
    list("project-a");
    await name("project-a", "Project A");
    const dismiss = () => {
      if (input === "Escape") fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      else fireEvent.click(screen.getByRole("button", { name: "Not now" }), { detail: 1 });
    };
    await act(async () => dismiss());
    expect(screen.getByRole("dialog")).toHaveTextContent("Project A");
    expect(response("project-a")).toBeUndefined();
    now += SPACE_PENDING_INPUT_ARM_DELAY_MS;
    dismiss();
    await waitFor(() => expect(response("project-a")).toMatchObject({ ok: false }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(reads).toEqual([]);
  },
);
