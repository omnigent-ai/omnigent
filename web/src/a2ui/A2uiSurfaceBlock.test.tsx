import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  a2uiSurfaceIndexFor,
  createA2uiSessionIndex,
  withActionAccepted,
  type OpenSurface,
} from "@/lib/a2uiSurfaces";
import type { A2uiSurfaceMutationItem } from "@/lib/conversationItems";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

import A2uiSurfaceBlock from "./A2uiSurfaceBlock";
import { rendererFor } from "./sessionRenderer";
import { FIXTURE_INSTANCE_ID, listFormMessages, listItems, mutationItem } from "./testFixtures";

const canEdit = vi.hoisted(() => ({ value: true }));
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => canEdit.value }));

const SESSION = "conv_form";
const ACTIONS_URL = `/v1/sessions/${SESSION}/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/actions`;

const openSurface: OpenSurface = {
  instanceId: FIXTURE_INSTANCE_ID,
  surfaceId: "booking",
  revision: 1,
  title: "Booking form",
  producer: { kind: "tool", name: "my-agent" },
  interactive: true,
  consumedComponentIds: [],
  consumedRevision: 1,
};

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>();
const loadMutations = vi.fn(async (_instanceId: string) => {});

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function seed(items: A2uiSurfaceMutationItem[], openSurfaces: OpenSurface[] = [openSurface]) {
  useChatStore.setState({
    conversationId: SESSION,
    blocks: itemsToBlocks(items),
    a2uiOpenSurfaces: openSurfaces,
    a2uiFetchedMutations: [],
    a2uiFetchFailures: [],
    a2uiIndex: createA2uiSessionIndex(),
    loadA2uiSurfaceMutations: loadMutations,
  });
}

async function renderBlock() {
  render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);
  return screen.findByRole("button", { name: "Submit" });
}

function postedBodies() {
  return fetchMock.mock.calls
    .filter(([input]) => String(input) === ACTIONS_URL)
    .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
}

beforeEach(() => {
  canEdit.value = true;
  fetchMock.mockReset();
  loadMutations.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  conversationRegistry.release("conv_fork");
  conversationRegistry.release("conv_pane");
});

describe("A2uiSurfaceBlock", () => {
  it("renders the form under a header with its title, producer and state", async () => {
    seed([mutationItem({ revision: 1 })]);
    await renderBlock();

    expect(screen.getByText("Booking form")).toBeInTheDocument();
    expect(screen.getByText("by my-agent")).toBeInTheDocument();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Open");
    expect(screen.getByRole("textbox", { name: "Note" })).toBeEnabled();
  });

  it("submits the contract body with the revision and component id, then marks it used", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "tool_result", action_cursor: 1 }),
    );
    const submit = await renderBlock();

    fireEvent.change(screen.getByRole("textbox", { name: "Note" }), { target: { value: "hi" } });
    fireEvent.click(submit);

    await waitFor(() => expect(submit).toBeDisabled());
    const [body] = postedBodies();
    expect(body).toEqual({
      action_id: expect.stringMatching(/^[0-9a-f]{32}$/),
      revision: 1,
      component_id: "submit",
      name: "submit",
      context: { date: "2026-12-04", note: "hi" },
    });
    expect(fetchMock.mock.calls[0]![1]?.method).toBe("POST");
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Submitted");
  });

  it("sends one action for a double click", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "message", action_cursor: 1 }),
    );
    const submit = await renderBlock();
    // Two dispatches before React re-renders, as a fast double click can deliver.
    const handler = rendererFor(a2uiSurfaceIndexFor(useChatStore.getState()))
      .handlers.get(FIXTURE_INSTANCE_ID)!
      .at(-1)!;
    const payload = {
      name: "submit",
      surfaceId: FIXTURE_INSTANCE_ID,
      sourceComponentId: "submit",
      timestamp: "2026-12-01T00:00:00Z",
      context: { date: "2026-12-04", note: "" },
    };

    handler(payload);
    handler(payload);

    await waitFor(() => expect(submit).toBeDisabled());
    expect(postedBodies()).toHaveLength(1);
  });

  it("still submits from one mount of a surface after another mount of it goes away", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "message", action_cursor: 1 }),
    );
    render(
      <section data-testid="first">
        <A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />
      </section>,
    );
    const second = render(
      <A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />,
    );
    second.unmount();

    fireEvent.click(
      await within(screen.getByTestId("first")).findByRole("button", { name: "Submit" }),
    );

    await waitFor(() => expect(postedBodies()).toHaveLength(1));
  });

  it("re-enables a button submitted at revision 1 once revision 2 applies", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "message", action_cursor: 1 }),
    );
    const submit = await renderBlock();
    fireEvent.click(submit);
    await waitFor(() => expect(submit).toBeDisabled());
    // The accepted event for the submit, as the session stream folds it.
    act(() => {
      useChatStore.setState((state) => ({
        a2uiOpenSurfaces: withActionAccepted(state.a2uiOpenSurfaces, {
          instanceId: FIXTURE_INSTANCE_ID,
          componentId: "submit",
          revision: 1,
        }),
      }));
    });
    expect(submit).toBeDisabled();

    act(() => {
      useChatStore.setState((state) => ({
        blocks: [
          ...state.blocks,
          ...itemsToBlocks([
            mutationItem({
              revision: 2,
              messages: [
                {
                  version: "1.0",
                  updateDataModel: { surfaceId: "booking", path: "/date", value: "2026-12-09" },
                },
              ],
            }),
          ]),
        ],
      }));
    });

    await waitFor(() => expect(screen.getByLabelText("Date")).toHaveValue("2026-12-09"));
    expect(submit).toBeEnabled();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Open");
  });

  it.each([
    { status: 409, code: "CONSUMED", buttonEnabled: false, state: "Submitted" },
    { status: 409, code: "CLOSED", buttonEnabled: false, state: "Closed" },
    { status: 403, code: "FORBIDDEN", buttonEnabled: false, state: "Read-only" },
  ])(
    "maps a $status $code answer to the $state state",
    async ({ status, code, buttonEnabled, state }) => {
      seed([mutationItem({ revision: 1 })]);
      fetchMock.mockResolvedValue(
        json(status, { error: { code, message: "no", revision: 1, action_cursor: 1 } }),
      );
      const submit = await renderBlock();

      fireEvent.click(submit);

      await waitFor(() =>
        expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent(state),
      );
      expect(submit.hasAttribute("disabled")).toBe(!buttonEnabled);
    },
  );

  it.each([
    { status: 422, code: "CONTEXT_MISMATCH", message: "note must be a string" },
    { status: 422, code: "UNDECLARED_ACTION", message: "submit declares no such action" },
    { status: 422, code: "FIXED_VALUE_CHANGED", message: "kind was changed" },
    { status: 413, code: "PAYLOAD_TOO_LARGE", message: "context is too large" },
    // A policy refusing this one action, not the viewer's access: the form stays usable.
    { status: 403, code: "POLICY_DENIED", message: "a policy blocked this submission" },
  ])(
    "shows a $status $code answer inline and re-enables the button",
    async ({ status, code, message }) => {
      seed([mutationItem({ revision: 1 })]);
      fetchMock.mockResolvedValue(json(status, { error: { code, message } }));
      const submit = await renderBlock();

      fireEvent.click(submit);

      expect(await screen.findByRole("alert")).toHaveTextContent(
        `This action couldn't be sent: ${message}`,
      );
      expect(submit).toBeEnabled();
      expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Open");
    },
  );

  it("retries a network failure once with the same action id, then shows it inline", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    const submit = await renderBlock();

    fireEvent.click(submit);

    expect(await screen.findByRole("alert")).toHaveTextContent("This action couldn't be sent");
    expect(submit).toBeEnabled();
    const [first, second] = postedBodies();
    expect(postedBodies()).toHaveLength(2);
    expect(second!.action_id).toBe(first!.action_id);
  });

  it("refetches the mutations on a stale revision, applies them and keeps the user's edits", async () => {
    seed([mutationItem({ revision: 1 })]);
    fetchMock.mockResolvedValue(
      json(409, { error: { code: "STALE_REVISION", revision: 2, action_cursor: 0 } }),
    );
    // The refetch brings the revision the submit raced: the agent moved the date.
    loadMutations.mockImplementationOnce(async () => {
      useChatStore.setState({
        a2uiFetchedMutations: [
          mutationItem({
            revision: 2,
            messages: [
              {
                version: "1.0",
                updateDataModel: { surfaceId: "booking", path: "/date", value: "2026-12-09" },
              },
            ],
          }),
        ],
      });
    });
    const submit = await renderBlock();
    fireEvent.change(screen.getByRole("textbox", { name: "Note" }), { target: { value: "draft" } });

    fireEvent.click(submit);

    await waitFor(() => expect(screen.getByLabelText("Date")).toHaveValue("2026-12-09"));
    expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, SESSION);
    expect(submit).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Note" })).toHaveValue("draft");
    expect(screen.getByRole("status")).toHaveTextContent("This form changed");
  });

  it("refuses a context over the size limit without sending it", async () => {
    seed([mutationItem({ revision: 1 })]);
    const submit = await renderBlock();
    fireEvent.change(screen.getByRole("textbox", { name: "Note" }), {
      target: { value: "é".repeat(6200) },
    });

    fireEvent.click(submit);

    expect(await screen.findByRole("alert")).toHaveTextContent(/This action couldn't be sent: /);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(submit).toBeEnabled();
  });

  it("keeps an unsent edit across an unrelated transcript update and a surface update", async () => {
    const errors = vi.spyOn(console, "error");
    seed([mutationItem({ revision: 1 })]);
    await renderBlock();
    fireEvent.change(screen.getByRole("textbox", { name: "Note" }), { target: { value: "draft" } });

    const dateUpdate = mutationItem({
      revision: 2,
      messages: [
        {
          version: "1.0",
          updateDataModel: { surfaceId: "booking", path: "/date", value: "2026-12-09" },
        },
      ],
    });
    act(() => {
      useChatStore.setState((state) => ({
        blocks: [
          ...state.blocks,
          ...itemsToBlocks([
            {
              id: "msg_1",
              type: "message",
              role: "assistant",
              response_id: "resp_2",
              status: "completed",
              content: [{ type: "output_text", text: "Thanks" }],
            },
            dateUpdate,
          ]),
        ],
      }));
    });

    await waitFor(() => expect(screen.getByLabelText("Date")).toHaveValue("2026-12-09"));
    expect(screen.getByRole("textbox", { name: "Note" })).toHaveValue("draft");
    // A revision is applied outside render, so no component updates mid-render.
    const midRender = errors.mock.calls.filter((call) =>
      String(call[0]).includes("while rendering a different component"),
    );
    expect(midRender).toEqual([]);
    errors.mockRestore();
  });

  it("waits for a missing revision instead of applying a later one, and fetches the gap", async () => {
    const dateUpdate = (revision: number, value: string) =>
      mutationItem({
        revision,
        messages: [
          { version: "1.0", updateDataModel: { surfaceId: "booking", path: "/date", value } },
        ],
      });
    seed([mutationItem({ revision: 1 }), dateUpdate(3, "2026-12-30")]);
    await renderBlock();

    expect(screen.getByLabelText("Date")).toHaveValue("2026-12-04");
    await waitFor(() => expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, SESSION));

    act(() => {
      useChatStore.setState({ a2uiFetchedMutations: [dateUpdate(2, "2026-12-20")] });
    });
    await waitFor(() => expect(screen.getByLabelText("Date")).toHaveValue("2026-12-30"));
  });

  it("fetches revisions the snapshot knows of but the transcript doesn't have", async () => {
    seed([mutationItem({ revision: 1 })], [{ ...openSurface, revision: 2 }]);
    await renderBlock();

    await waitFor(() => expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, SESSION));
  });

  it("renders a surface missing from open_surfaces as historical, with no enabled buttons", async () => {
    seed([mutationItem({ revision: 1 })], []);
    const submit = await renderBlock();

    expect(submit).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Note" })).toBeDisabled();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Historical");
  });

  it("keeps a surface read-only for a viewer without edit access", async () => {
    canEdit.value = false;
    seed([mutationItem({ revision: 1 })]);
    const submit = await renderBlock();

    expect(submit).toBeDisabled();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Read-only");
  });

  it("labels an MCP surface and leaves its buttons inert", async () => {
    const mcp = { kind: "mcp" as const, name: "weather" };
    seed(
      [mutationItem({ revision: 1, producer: mcp, interactive: false })],
      [{ ...openSurface, producer: mcp, interactive: false }],
    );
    const submit = await renderBlock();

    expect(screen.getByText("MCP · weather")).toBeInTheDocument();
    expect(submit).toBeDisabled();
    fireEvent.click(submit);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("shows the error fallback for a revision that expands past the component budget", async () => {
    seed([mutationItem({ revision: 1, messages: listFormMessages(2001) })]);
    render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);

    expect(await screen.findByTestId("a2ui-surface-fallback")).toBeInTheDocument();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Error");
    expect(screen.queryByText("item 0")).toBeNull();
  });

  it("shows the error fallback when a data-model change expands past the component budget", async () => {
    seed([mutationItem({ revision: 1, messages: listFormMessages(3) })]);
    render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);
    expect(await screen.findByText("item 2")).toBeInTheDocument();
    const surface = rendererFor(a2uiSurfaceIndexFor(useChatStore.getState())).processor.getSurface(
      FIXTURE_INSTANCE_ID,
    )!;

    act(() => {
      surface.dataModel.set("/items", listItems(2001));
    });

    expect(await screen.findByTestId("a2ui-surface-fallback")).toBeInTheDocument();
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Error");
    expect(screen.queryByText("item 2000")).toBeNull();
  });

  it("shows the raw messages behind a disclosure when the surface can't render", async () => {
    const broken = mutationItem({
      revision: 1,
      messages: [
        {
          version: "1.0",
          createSurface: {
            surfaceId: "booking",
            catalogId: "urn:omnigent:a2ui:catalog:basic-subset:v1",
          },
        },
        {
          version: "1.0",
          updateComponents: {
            surfaceId: "booking",
            components: [{ id: "root", component: "Video", url: "https://example.com/v.mp4" }],
          },
        },
      ],
    });
    seed([broken]);
    render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);

    const fallback = await screen.findByTestId("a2ui-surface-fallback");
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Error");
    expect(fallback.tagName).toBe("DETAILS");
    expect(fallback).not.toHaveAttribute("open");
    expect(fallback).toHaveTextContent('"component": "Video"');
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  });
  it("treats a copied surface in another conversation's pane as historical", async () => {
    seed([mutationItem({ revision: 1 })]);
    conversationRegistry.acquire("conv_fork").setState({
      blocks: itemsToBlocks([mutationItem({ revision: 1 })]),
      a2uiOpenSurfaces: [],
      a2uiFetchedMutations: [],
      a2uiIndex: createA2uiSessionIndex(),
    });
    render(
      <ConversationScopeContext.Provider value="conv_fork">
        <A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />
      </ConversationScopeContext.Provider>,
    );

    const submit = await screen.findByRole("button", { name: "Submit" });
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Historical");
    expect(submit).toBeDisabled();
  });

  it("submits a pane's own surface to the pane's session", async () => {
    useChatStore.setState({ conversationId: SESSION, blocks: [], a2uiOpenSurfaces: [] });
    conversationRegistry.acquire("conv_pane").setState({
      blocks: itemsToBlocks([mutationItem({ revision: 1 })]),
      a2uiOpenSurfaces: [openSurface],
      a2uiFetchedMutations: [],
      a2uiIndex: createA2uiSessionIndex(),
    });
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "message", action_cursor: 1 }),
    );
    render(
      <ConversationScopeContext.Provider value="conv_pane">
        <A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />
      </ConversationScopeContext.Provider>,
    );
    const submit = await screen.findByRole("button", { name: "Submit" });

    fireEvent.click(submit);

    await waitFor(() => expect(submit).toBeDisabled());
    expect(String(fetchMock.mock.calls[0]![0])).toBe(
      `/v1/sessions/conv_pane/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/actions`,
    );
  });

  it("submits without crypto.randomUUID, as on a plain-http deployment", async () => {
    seed([mutationItem({ revision: 1 })]);
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
    fetchMock.mockResolvedValue(
      json(200, { action_id: "x", status: "accepted", delivery: "message", action_cursor: 1 }),
    );
    const submit = await renderBlock();

    fireEvent.click(submit);

    await waitFor(() => expect(submit).toBeDisabled());
    expect(postedBodies()[0]!.action_id).toMatch(/^[0-9a-f]{32}$/);
    expect(screen.getByTestId("a2ui-surface-state")).toHaveTextContent("Submitted");
  });
  it("shows a failed fetch in place of the surface, with a Retry that refetches", async () => {
    seed([]);
    useChatStore.setState({ a2uiFetchFailures: [FIXTURE_INSTANCE_ID] });
    render(<A2uiSurfaceBlock instanceId={FIXTURE_INSTANCE_ID} title="Booking form" />);

    expect(await screen.findByText("Couldn't load this form")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(loadMutations).toHaveBeenCalledWith(FIXTURE_INSTANCE_ID, SESSION);
  });

  it("replaces a loaded surface with the error when its refetch fails", async () => {
    seed([mutationItem({ revision: 1 })]);
    await renderBlock();

    act(() => {
      useChatStore.setState({ a2uiFetchFailures: [FIXTURE_INSTANCE_ID] });
    });

    expect(await screen.findByText("Couldn't load this form")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
  });
});
