// Guards role visibility and file access through rendered ticket journeys.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { useState, type ComponentProps } from "react";
import type * as IdentityModule from "@/lib/identity";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as WorkspaceFilesModule from "@/hooks/useWorkspaceChangedFiles";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, type FactoryStage } from "@/lib/factoryApi";
import { resetWorkspaceDraftOwnerForTests } from "@/lib/workspaceDraftOwner";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { clearFactoryDraftsForTests, useFactoryDraft } from "./factoryTicketDrafts";

const mocks = vi.hoisted(() => ({
  viewer: "ann.lee@example.com" as string | null,
  phone: false,
  copyText: vi.fn(async (_text: string) => undefined),
  identityListeners: new Set<() => void>(),
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => mocks.viewer }));
// Drafts are kept once the server has said who's signed in.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getIdentityStatus: () => ({ kind: "signedIn", userId: mocks.viewer }),
  getCurrentUserId: () => mocks.viewer,
  subscribeIdentity: (listener: () => void) => {
    mocks.identityListeners.add(listener);
    return () => mocks.identityListeners.delete(listener);
  },
}));
vi.mock("@/lib/clipboard", () => ({ copyText: mocks.copyText }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => mocks.phone }));
// Only the Lead's workspace holds this file; listing a workspace is beyond this panel's tests.
const LEAD_FILE = "web/src/auth/redirect.ts";
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceFilesModule>()),
  useWorkspaceFileExists: (sessionId: string | undefined, path: string | null) => ({
    exists: sessionId === "lead-1" && path === LEAD_FILE,
    isDirectory: false,
    settled: true,
  }),
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const RELATED_ID = "11111111111111112222222222222222";
const ENGINEER_ID = "b".repeat(32);
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const TICKET = `${PROJECT}/tickets/${TICKET_ID}`;
const STAGES: FactoryStage[] = [
  { id: "open", name: "Open" },
  { id: "done", name: "Done" },
];

interface Recorded {
  method: string;
  path: string;
  /** The request's query string, e.g. `?after=…&limit=50`. */
  query: string;
  body: unknown;
}
type Reply = [status: number, body: unknown];

function ticket(overrides: Record<string, unknown> = {}) {
  return {
    id: TICKET_ID,
    project_id: PROJECT_ID,
    title: "Fix the login redirect",
    description: "It loops after **sign-in**.",
    stage_id: "open",
    labels: [],
    related_ids: [],
    latest_update: null,
    requested_by: "owner@example.com",
    comment_count: 0,
    last_position: 0,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_100,
    ask: null,
    ...overrides,
  };
}

function identity(id: string, name: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    name,
    is_lead: id === "orchestrator",
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: id === "orchestrator",
    retired: null,
    ...overrides,
  };
}

const IDENTITIES = {
  object: "list",
  data: [
    identity("orchestrator", "Lead", { active_session_id: "lead-1" }),
    identity(ENGINEER_ID, "Engineer", { active_session_id: "eng-1" }),
  ],
  next_cursor: null,
  router_identity_id: null,
};

const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });

/** A server for one ticket; *override* answers a request first. */
function serve(
  shown: Record<string, unknown>,
  override?: (method: string, path: string, body: unknown) => Reply | Promise<Reply> | undefined,
): Recorded[] {
  const recorded: Recorded[] = [];
  function answer(method: string, path: string, body: unknown): Reply | Promise<Reply> {
    const fromOverride = override?.(method, path, body);
    if (fromOverride) return fromOverride;
    if (path === TICKET && method === "GET") return [200, ticket(shown)];
    if (path === TICKET && method === "PATCH") return [200, ticket(shown)];
    if (path === `${TICKET}/events`) return [200, list([])];
    if (path === `${TICKET}/pull-requests`) return [200, list([])];
    if (path === `${TICKET}/pull-requests/status`) return [200, list([])];
    if (path === `${TICKET}/sessions`) return [200, list([])];
    if (path === `${TICKET}/attachments`) return [200, list([])];
    if (path === `${TICKET}/seen`) return [200, { ticket_id: TICKET_ID, seen_position: 0 }];
    if (path === `${TICKET}/comments`) return [200, { ticket: ticket(shown), comment: {} }];
    if (path === `${PROJECT}/identities`) return [200, IDENTITIES];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  }
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      recorded.push({ method, path: url.pathname, query: url.search, body });
      const [status, reply] = await answer(method, url.pathname, body);
      return new Response(JSON.stringify(reply), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return recorded;
}

function renderPanel(
  canEdit: boolean,
  client = newClient(),
  overrides: Partial<ComponentProps<typeof FactoryTicketPanel>> = {},
  readyTitle = "Fix the login redirect",
) {
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[`/projects/Payments?ticket=${TICKET_ID}`]}>
            <Routes>
              <Route
                path="/projects/:projectName"
                element={<Panel canEdit={canEdit} overrides={overrides} />}
              />
              <Route path="/c/:sessionId" element={<SessionPage />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return screen.findByRole("region", { name: readyTitle }).then(() => client);
}

function Panel({
  canEdit,
  overrides,
}: {
  canEdit: boolean;
  overrides: Partial<ComponentProps<typeof FactoryTicketPanel>>;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <FactoryTicketPanel
      projectId={PROJECT_ID}
      ticketId={TICKET_ID}
      stages={STAGES}
      canEdit={canEdit}
      boardHref="?"
      expanded={expanded}
      onExpandedChange={setExpanded}
      onClose={() => undefined}
      {...overrides}
    />
  );
}

function NewerDraft({ title, description }: { title?: string; description?: string }) {
  const [, setTitle] = useFactoryDraft(PROJECT_ID, TICKET_ID, "title");
  const [, setDescription] = useFactoryDraft(PROJECT_ID, TICKET_ID, "description");
  return (
    <button
      type="button"
      onClick={() => {
        if (title !== undefined) setTitle(title);
        if (description !== undefined) setDescription(description);
      }}
    >
      Newer edit
    </button>
  );
}

/** Where a session link landed. */
function SessionPage() {
  const location = useLocation();
  return <output data-testid="session-page">{`${location.pathname}${location.search}`}</output>;
}

function newClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function writes(recorded: Recorded[], method: string, path: string): unknown[] {
  return recorded
    .filter((request) => request.method === method && request.path === path)
    .map((request) => request.body);
}

beforeEach(() => {
  mocks.viewer = "ann.lee@example.com";
  mocks.phone = false;
  mocks.copyText.mockClear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  // Ticket drafts outlive a render, so each test starts without another's.
  clearFactoryDraftsForTests();
  resetWorkspaceDraftOwnerForTests();
  sessionStorage.clear();
  vi.restoreAllMocks();
});

describe("Factory ticket details", () => {
  it("renders the description as Markdown and copies the ticket's link", async () => {
    serve({});
    await renderPanel(false);
    const description = screen.getByTestId("factory-ticket-description");
    expect(description.querySelector('[data-streamdown="strong"]')).toHaveTextContent("sign-in");
    fireEvent.click(screen.getByRole("button", { name: "Copy link to ticket" }));
    await waitFor(() => expect(mocks.copyText).toHaveBeenCalledTimes(1));
    expect(mocks.copyText.mock.calls[0][0]).toMatch(
      new RegExp(`/projects/Payments\\?ticket=${TICKET_ID}$`),
    );
  });

  it("enters the chosen field, returns focus on cancel, and keeps the comment draft", async () => {
    serve({});
    await renderPanel(true);
    const comment = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(comment, { target: { value: "Keep my comment" } });
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    const title = screen.getByRole("textbox", { name: "Title" });
    expect(title).toHaveFocus();
    fireEvent.change(title, { target: { value: "Unsent title" } });
    fireEvent.keyDown(title, { key: "Escape" });
    expect(screen.getByRole("button", { name: /^Edit title: / })).toHaveFocus();
    expect(comment).toHaveValue("Keep my comment");
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveFocus();
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Fix the login redirect");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Edit description" })).toHaveFocus();
    cleanup();
    await renderPanel(true);
    expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("Keep my comment");
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
  });

  it("adds an empty description and blocks a blank title without losing entered text", async () => {
    const recorded = serve({ description: "" });
    await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: "Add description" }));
    const description = screen.getByRole("textbox", { name: "Description" });
    expect(description).toHaveFocus();
    fireEvent.change(description, { target: { value: "New **details**" } });
    const title = screen.getByRole("textbox", { name: "Title" });
    fireEvent.change(title, { target: { value: " " } });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.submit(description.closest("form")!);
    await act(async () => {});
    expect(writes(recorded, "PATCH", TICKET)).toHaveLength(0);
    expect(description).toHaveValue("New **details**");
    fireEvent.keyDown(description, { key: "Escape" });
    expect(screen.getByRole("button", { name: "Add description" })).toHaveFocus();
  });

  it("retains fields and caret through expanded widths, and resumes a draft without stealing focus", async () => {
    serve({});
    let width = 1000;
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => width);
    const client = await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    const description = screen.getByRole("textbox", { name: "Description" }) as HTMLTextAreaElement;
    fireEvent.change(description, { target: { value: "Unsent description" } });
    description.setSelectionRange(3, 3);
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    expect(screen.getByRole("textbox", { name: "Description" })).toBe(description);
    expect(description).toHaveFocus();
    expect(description.selectionStart).toBe(3);
    width = 500;
    fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
    expect(screen.getByRole("textbox", { name: "Description" })).toBe(description);
    expect(description).toHaveValue("Unsent description");
    fireEvent.change(description, { target: { value: "Retained description" } });
    cleanup();
    render(<button type="button">Tools</button>);
    const tools = screen.getByRole("button", { name: "Tools" });
    tools.focus();
    await renderPanel(true, client);
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(
      "Retained description",
    );
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Fix the login redirect");
    expect(tools).toHaveFocus();
    screen.getByTestId("factory-ticket-panel").setAttribute("hidden", "");
    fireEvent.click(screen.getByRole("button", { name: "Cancel", hidden: true }));
    expect(tools).toHaveFocus();
  });

  it.each([
    { name: "nonempty", title: "  Updated title  ", description: "Keep **all** input" },
    { name: "cleared description", title: null, description: "" },
    { name: "expired failure", title: null, description: "Keep this input", expireCache: true },
  ])(
    "preserves a pending $name save and its refusal after remount, posts once, and retries without taking tool focus",
    async ({ title, description: text, expireCache }) => {
      if (expireCache) vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        let finish!: (reply: Reply) => void;
        let fail = true;
        const recorded = serve({}, (method, path) =>
          method === "PATCH" && path === TICKET && fail
            ? new Promise<Reply>((resolve) => {
                finish = resolve;
              })
            : undefined,
        );
        const client = await renderPanel(true);
        fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
        if (title !== null)
          fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
            target: { value: title },
          });
        const description = screen.getByRole("textbox", { name: "Description" });
        fireEvent.change(description, { target: { value: text } });
        fireEvent.submit(description.closest("form")!);
        await waitFor(() => expect(writes(recorded, "PATCH", TICKET)).toHaveLength(1));
        cleanup();
        await renderPanel(true, client);
        const resumed = screen.getByRole("textbox", { name: "Description" });
        expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
        expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
        fireEvent.submit(resumed.closest("form")!);
        await act(async () => {});
        expect(writes(recorded, "PATCH", TICKET)).toHaveLength(1);
        await act(async () => {
          finish([403, { error: { message: "Editor access required" } }]);
        });
        expect(await screen.findByRole("alert")).toHaveTextContent("Editor access required");
        expect(resumed).toHaveValue(text);
        cleanup();
        if (expireCache)
          await act(async () => {
            await vi.advanceTimersByTimeAsync(6 * 60_000);
          });
        await renderPanel(true, client);
        expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(text);
        expect(await screen.findByRole("alert")).toHaveTextContent("Editor access required");
        const editKey = [...factoryKeys.ticket(PROJECT_ID, TICKET_ID), "edit"];
        const otherSubmission = {
          sent: { title: "Other account draft" },
          sender: { owner: "other@example.test", known: true },
          scope: JSON.stringify(["other@example.test", PROJECT_ID, TICKET_ID]),
        };
        const otherFailure = expireCache
          ? client.getMutationCache().build(client, {
              mutationKey: editKey,
              gcTime: Number.POSITIVE_INFINITY,
              mutationFn: async (_submission: typeof otherSubmission) => {
                throw new Error("Other account refusal");
              },
            })
          : null;
        if (otherFailure) {
          await act(async () => {
            await expect(otherFailure.execute(otherSubmission)).rejects.toThrow(
              "Other account refusal",
            );
          });
          expect(screen.getByRole("alert")).toHaveTextContent("Editor access required");
        }
        render(<button type="button">Tools</button>);
        const tools = screen.getByRole("button", { name: "Tools" });
        tools.focus();
        fail = false;
        fireEvent.submit(screen.getByRole("textbox", { name: "Description" }).closest("form")!);
        await waitFor(() => expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull());
        const sent = { ...(title !== null ? { title: title.trim() } : {}), description: text };
        expect(writes(recorded, "PATCH", TICKET)).toEqual([sent, sent]);
        expect(tools).toHaveFocus();
        if (otherFailure) {
          const attempts = client.getMutationCache().findAll({ mutationKey: editKey, exact: true });
          expect(attempts.filter((attempt) => attempt.state.status === "error")).toEqual([
            otherFailure,
          ]);
          expect(attempts.filter((attempt) => attempt.state.status === "success")).toHaveLength(1);
        }
      } finally {
        if (expireCache) vi.useRealTimers();
      }
    },
  );

  it.each(["Sent description", ""])(
    "clears a detached save's unchanged %j sibling and preserves newer drafts",
    async (description) => {
      let finish!: (reply: Reply) => void;
      let firstSave = true;
      const shown = { title: "Fix the login redirect", description: "It loops after **sign-in**." };
      const recorded = serve(shown, (method, path, body) => {
        if (method !== "PATCH" || path !== TICKET) return;
        if (!firstSave) {
          Object.assign(shown, body);
          return;
        }
        firstSave = false;
        return new Promise<Reply>((resolve) => {
          finish = resolve;
        });
      });
      const client = await renderPanel(true);
      fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
      fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
        target: { value: "Sent title" },
      });
      fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
        target: { value: description },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded, "PATCH", TICKET)).toHaveLength(1));
      cleanup();
      render(<NewerDraft title="Newer title" />);
      fireEvent.click(screen.getByRole("button", { name: "Newer edit" }));
      cleanup();
      act(() => {
        mocks.viewer = "other@example.test";
        for (const notify of [...mocks.identityListeners]) notify();
      });
      await renderPanel(true, client);
      const mountedPanel = screen.getByTestId("factory-ticket-panel");
      expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
      const otherWriter = render(<NewerDraft title="Sent title" />);
      fireEvent.click(screen.getByRole("button", { name: "Newer edit" }));
      otherWriter.unmount();
      expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Sent title");
      await act(async () => {
        Object.assign(shown, { title: "Sent title", description });
        finish([200, ticket(shown)]);
      });
      expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Sent title");
      await act(async () => {
        shown.description = "A newer description from the server";
        await client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) });
      });
      act(() => {
        mocks.viewer = "ann.lee@example.com";
        for (const notify of [...mocks.identityListeners]) notify();
      });
      expect(screen.getByTestId("factory-ticket-panel")).toBe(mountedPanel);
      expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Newer title");
      await waitFor(() =>
        expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(shown.description),
      );
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes(recorded, "PATCH", TICKET)).toHaveLength(2));
      expect(writes(recorded, "PATCH", TICKET)).toEqual([
        { title: "Sent title", description },
        { title: "Newer title" },
      ]);
      await waitFor(() => expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull());
      act(() => {
        mocks.viewer = "other@example.test";
        for (const notify of [...mocks.identityListeners]) notify();
      });
      expect(screen.getByTestId("factory-ticket-panel")).toBe(mountedPanel);
      expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Sent title");
    },
  );

  it("does not revive a dirty local copy when another form discards the shared draft", async () => {
    serve({});
    await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Dirty local copy" },
    });
    render(<NewerDraft title="" description="" />);
    fireEvent.click(screen.getByRole("button", { name: "Newer edit" }));
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Fix the login redirect");
  });

  it.each(["previously local", "from another form"] as const)(
    "does not recreate a cleared %s sibling draft when typing in the other field",
    async (source) => {
      const shown = { description: "Original server description" };
      const recorded = serve(shown);
      const client = await renderPanel(true);
      fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
      if (source === "previously local") {
        fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
          target: { value: "First title edit" },
        });
        fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
          target: { value: "Local description" },
        });
      }
      const external = render(
        <NewerDraft
          description={source === "previously local" ? "" : "Other form's description"}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Newer edit" }));
      if (source === "previously local") {
        shown.description = "First newer server description";
        await act(async () => {
          await client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) });
        });
      }
      fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
        target: { value: "Latest title edit" },
      });
      if (source === "from another form") {
        external.rerender(<NewerDraft description="" />);
        fireEvent.click(screen.getByRole("button", { name: "Newer edit" }));
      }
      expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(shown.description);
      shown.description = "Final server description";
      cleanup();
      await renderPanel(true, client);
      await waitFor(() =>
        expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(shown.description),
      );
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(writes(recorded, "PATCH", TICKET)).toEqual([{ title: "Latest title edit" }]),
      );
    },
  );

  it("does not persist an untouched server snapshot or submit it after a remote update", async () => {
    const shown = { title: "Fix the login redirect", description: "Original description" };
    const recorded = serve(shown);
    const client = await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.submit(screen.getByRole("textbox", { name: "Description" }).closest("form")!);
    await act(async () => {});
    expect(writes(recorded, "PATCH", TICKET)).toHaveLength(0);
    shown.description = "Newer server description";
    cleanup();
    await renderPanel(true, client);
    await waitFor(() =>
      expect(screen.getByTestId("factory-ticket-description")).toHaveTextContent(
        "Newer server description",
      ),
    );
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    const description = screen.getByRole("textbox", { name: "Description" });
    expect(description).toHaveValue("Newer server description");
    fireEvent.change(description, { target: { value: "Temporary edit" } });
    fireEvent.change(description, { target: { value: "Newer server description" } });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    cleanup();
    await renderPanel(true, client);
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
  });

  it("keeps a dismissed save refusal dismissed after cancel and remount", async () => {
    serve({}, (method, path) =>
      method === "PATCH" && path === TICKET
        ? [409, { error: { message: "Save refused" } }]
        : undefined,
    );
    const client = await renderPanel(true);
    fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
      target: { value: "Keep the comment" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Changed title" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Save refused");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    cleanup();
    await renderPanel(true, client);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
    expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("Keep the comment");
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "New edit after cancel" },
    });
    cleanup();
    await renderPanel(true, client);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("New edit after cancel");
  });

  it.each(["title", "description"] as const)(
    "saves only a drafted %s after an untouched sibling changes on the server",
    async (field) => {
      const shown = { title: "Fix the login redirect", description: "Original description" };
      const recorded = serve(shown);
      const client = await renderPanel(true);
      fireEvent.click(
        screen.getByRole("button", {
          name: field === "title" ? /^Edit title: / : "Edit description",
        }),
      );
      fireEvent.change(
        screen.getByRole("textbox", { name: field === "title" ? "Title" : "Description" }),
        { target: { value: "My edited text" } },
      );
      cleanup();
      if (field === "title") shown.description = "Newer server description";
      else shown.title = "Server rename";
      await renderPanel(true, client, {}, shown.title);
      const sibling = screen.getByRole("textbox", {
        name: field === "title" ? "Description" : "Title",
      });
      await waitFor(() =>
        expect(sibling).toHaveValue(field === "title" ? shown.description : shown.title),
      );
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(writes(recorded, "PATCH", TICKET)).toEqual([{ [field]: "My edited text" }]),
      );
      await waitFor(() => expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull());
    },
  );

  it.each([
    { name: "the open form", remount: false, title: null },
    { name: "a remounted form", remount: true, title: null },
    { name: "a remounted title edit", remount: true, title: "Renamed ticket" },
  ])(
    "can clear a description in $name without patching untouched fields",
    async ({ remount, title }) => {
      const recorded = serve({});
      const client = await renderPanel(true);
      fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
      if (title !== null)
        fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
          target: { value: title },
        });
      fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
        target: { value: "" },
      });
      if (remount) {
        cleanup();
        await renderPanel(true, client);
      }
      expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue("");
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(writes(recorded, "PATCH", TICKET)).toEqual([
          { ...(title !== null ? { title } : {}), description: "" },
        ]),
      );
    },
  );

  it("keeps different projects' inline edits apart", async () => {
    const otherProject = "a".repeat(32);
    const otherTicket = `/v1/projects/${otherProject}/tickets/${TICKET_ID}`;
    serve({}, (method, path) =>
      method === "GET" && path === otherTicket
        ? [200, ticket({ project_id: otherProject })]
        : undefined,
    );
    const client = await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "First project draft" },
    });
    cleanup();
    await renderPanel(true, client, { projectId: otherProject });
    expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Edit title: / }));
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Fix the login redirect");
    cleanup();
    await renderPanel(true, client);
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("First project draft");
  });

  it("adds and removes labels, and shows the server's refusal of a protected one", async () => {
    const recorded = serve({ labels: [{ key: "risk", value: "" }] }, (method, path, body) => {
      const added = (body as { add_labels?: { key: string }[] } | undefined)?.add_labels;
      if (method === "PATCH" && path === TICKET && added?.[0]?.key === "kind") {
        return [403, { error: { code: "forbidden", message: "Only a Manager can set kind" } }];
      }
      return undefined;
    });
    await renderPanel(true);
    fireEvent.click(screen.getByRole("button", { name: "Edit labels" }));
    const editor = await screen.findByRole("dialog");
    fireEvent.change(within(editor).getByRole("textbox", { name: "Label" }), {
      target: { value: "area" },
    });
    fireEvent.change(within(editor).getByRole("textbox", { name: "Value" }), {
      target: { value: "auth" },
    });
    fireEvent.click(within(editor).getByRole("button", { name: "Add label" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET)).toEqual([
        { add_labels: [{ key: "area", value: "auth" }] },
      ]),
    );
    fireEvent.change(within(editor).getByRole("textbox", { name: "Label" }), {
      target: { value: "kind" },
    });
    fireEvent.click(within(editor).getByRole("button", { name: "Add label" }));
    expect(await within(editor).findByRole("alert")).toHaveTextContent(
      "You can't do this: Only a Manager can set kind",
    );
    fireEvent.click(within(editor).getByRole("button", { name: "Remove risk" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET).at(-1)).toEqual({ remove_labels: ["risk"] }),
    );
  });

  it("assigns a role from the picker, and the default role clears the assignee", async () => {
    const recorded = serve({
      labels: [{ key: "assignee", value: "Engineer", identity_id: ENGINEER_ID }],
    });
    await renderPanel(true);
    const picker = await screen.findByRole("combobox", { name: "Assignee" });
    await waitFor(() => expect(picker).toHaveTextContent("Engineer"));
    fireEvent.click(picker);
    fireEvent.click(await screen.findByRole("option", { name: "Lead (default)" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET)).toEqual([{ remove_labels: ["assignee"] }]),
    );
  });

  it("clears a ticket assigned to the default role itself", async () => {
    const recorded = serve({
      labels: [{ key: "assignee", value: "Lead", identity_id: "00000000000000000000000000000001" }],
    });
    await renderPanel(true);
    const picker = await screen.findByRole("combobox", { name: "Assignee" });
    // Assigned explicitly, it reads as the role, not as the default.
    await waitFor(() => expect(picker).toHaveTextContent("Lead"));
    expect(picker).not.toHaveTextContent("(default)");
    fireEvent.click(picker);
    fireEvent.click(await screen.findByRole("option", { name: "Lead (default)" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET)).toEqual([{ remove_labels: ["assignee"] }]),
    );
  });

  it("assigns a role other than the default one", async () => {
    const recorded = serve({});
    await renderPanel(true);
    const picker = await screen.findByRole("combobox", { name: "Assignee" });
    await waitFor(() => expect(picker).toHaveTextContent("Lead (default)"));
    fireEvent.click(picker);
    fireEvent.click(await screen.findByRole("option", { name: "Engineer" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET)).toEqual([
        { add_labels: [{ key: "assignee", value: ENGINEER_ID }] },
      ]),
    );
  });

  it("says when the project's roles couldn't load, and tries again", async () => {
    let fail = true;
    serve({}, (_method, path) =>
      fail && path === `${PROJECT}/identities` ? [500, { error: { message: "Down" } }] : undefined,
    );
    await renderPanel(true);
    const roles = await screen.findByRole("region", { name: "Roles and sessions" });
    expect(await within(roles).findByRole("alert")).toHaveTextContent(
      "Couldn’t load the project’s roles.",
    );
    fail = false;
    fireEvent.click(within(roles).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("combobox", { name: "Assignee" })).toBeInTheDocument();
  });

  it.each([
    ["a Lead session the viewer can read", 200, false, true],
    ["a Lead session the viewer can't read", 403, false, false],
    ["a Lead session that's gone", 404, false, false],
    ["a cached Lead session the viewer can no longer read", 403, true, false],
    ["a claimed Lead session that is still starting", 404, false, false, true],
  ])(
    "binds description and comment file paths to %s only once a read succeeds",
    async (_name, status, cached, bound, starting = false) => {
      const recorded = serve(
        { description: `The guard is in [redirect.ts](${LEAD_FILE}).` },
        (_method, path) => {
          if (path === `${PROJECT}/identities` && starting) {
            return [
              200,
              {
                ...IDENTITIES,
                data: IDENTITIES.data.map((role) => ({
                  ...role,
                  starting: role.is_lead,
                })),
              },
            ];
          }
          if (path === `${TICKET}/events`) {
            const cites = {
              id: "event-0",
              position: 0,
              kind: "comment",
              user_id: null,
              session_id: "eng-1",
              payload: { text: `Fixed in [redirect.ts](${LEAD_FILE}).`, audience: "human" },
              created_at: 1_700_000_000,
            };
            return [200, list([cites])];
          }
          if (path === "/v1/sessions/lead-1") {
            return status === 200
              ? [200, { id: "lead-1", title: "Lead", status: "idle", labels: {} }]
              : [status, { error: { message: "No" } }];
          }
          return undefined;
        },
      );
      const client = newClient();
      // A row another view cached a moment ago doesn't count as a read made now.
      if (cached) {
        client.setQueryData(
          ["conversation-backfill", "lead-1"],
          { id: "lead-1", title: "Lead", status: "idle", labels: {} },
          { updatedAt: Date.now() - 60_000 },
        );
      }
      await renderPanel(false, client);
      const roles = await screen.findByRole("region", { name: "Roles and sessions" });
      await waitFor(() =>
        expect(within(roles).getAllByTestId("factory-role-status")[0]).toHaveTextContent(
          starting ? "Starting" : bound ? "Idle" : "Unavailable",
        ),
      );
      // Every read has settled, so a bound workspace would have been asked for by now.
      await waitFor(() => expect(client.isFetching()).toBe(0));
      const workspace = recorded.some((request) =>
        request.path.startsWith("/v1/sessions/lead-1/resources/"),
      );
      expect(workspace).toBe(bound);
      const description = screen.getByTestId("factory-ticket-description");
      // The activity's comments open paths through the same Lead session, or not at all.
      const comment = await screen.findByTestId("factory-ticket-event");
      expect(comment).toHaveTextContent("Fixed in redirect.ts.");
      expect(within(comment).queryAllByRole("button", { name: "redirect.ts" })).toHaveLength(
        bound ? 1 : 0,
      );
      if (!bound) {
        expect(within(description).queryByRole("button", { name: "redirect.ts" })).toBeNull();
        return;
      }
      // The file opens in the Lead session's viewer, at the path the description cites.
      fireEvent.click(within(description).getByRole("button", { name: "redirect.ts" }));
      expect(await screen.findByTestId("session-page")).toHaveTextContent(
        `/c/lead-1?file=${encodeURIComponent(LEAD_FILE)}`,
      );
    },
  );

  it("rereads the Lead session's access on its refresh: a blip keeps file links, a refusal drops them", async () => {
    let reply: [number, unknown] = [
      200,
      { id: "lead-1", title: "Lead", status: "running", labels: {} },
    ];
    const recorded = serve(
      { description: `The guard is in [redirect.ts](${LEAD_FILE}).` },
      (_method, path) => (path === "/v1/sessions/lead-1" ? reply : undefined),
    );
    const leadReads = () =>
      recorded.filter((request) => request.path === "/v1/sessions/lead-1").length;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const client = await renderPanel(false);
      const description = screen.getByTestId("factory-ticket-description");
      expect(await within(description).findByRole("button", { name: "redirect.ts" })).toBeVisible();
      const leadStatus = () =>
        within(screen.getByRole("region", { name: "Roles and sessions" })).getAllByTestId(
          "factory-role-status",
        )[0];
      await waitFor(() => expect(leadStatus()).toHaveTextContent("Running"));
      // A failed refresh keeps what the last read showed.
      reply = [503, { error: { message: "Busy" } }];
      const readsBefore = leadReads();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      // Both reads of the Lead (its card and the link check) have failed and settled.
      await waitFor(() => expect(leadReads()).toBeGreaterThanOrEqual(readsBefore + 2));
      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(leadStatus()).toHaveTextContent("Running");
      expect(within(description).getByRole("button", { name: "redirect.ts" })).toBeVisible();
      // A refusal on the next refresh unbinds the links and marks the card.
      reply = [403, { error: { message: "Forbidden" } }];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      await waitFor(() => expect(leadStatus()).toHaveTextContent("Unavailable"));
      await waitFor(() =>
        expect(within(description).queryByRole("button", { name: "redirect.ts" })).toBeNull(),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("treats the router as the default assignee when the owner chose another role", async () => {
    const recorded = serve({}, (_method, path) =>
      path === `${PROJECT}/identities`
        ? [200, { ...IDENTITIES, router_identity_id: ENGINEER_ID }]
        : undefined,
    );
    await renderPanel(true);
    const picker = await screen.findByRole("combobox", { name: "Assignee" });
    await waitFor(() => expect(picker).toHaveTextContent("Engineer (default)"));
    fireEvent.click(picker);
    fireEvent.click(await screen.findByRole("option", { name: "Lead" }));
    await waitFor(() =>
      expect(writes(recorded, "PATCH", TICKET)).toEqual([
        { add_labels: [{ key: "assignee", value: "orchestrator" }] },
      ]),
    );
  });

  it("shows who has the ticket when no offered role matches", async () => {
    serve({
      labels: [{ key: "assignee", value: "Writer", identity_id: "c".repeat(32), retired: true }],
    });
    await renderPanel(true);
    expect(await screen.findByRole("combobox", { name: "Assignee" })).toHaveTextContent(
      "Writer (retired)",
    );
  });

  it("shows a Viewer the labels and assignee without editing controls", async () => {
    const url = "https://github.com/example/repo/pull/7";
    serve(
      {
        labels: [
          { key: "assignee", value: "Engineer", identity_id: ENGINEER_ID },
          { key: "approved", value: "0123456789abcdef0123456789abcdef01234567" },
        ],
      },
      (method, path) =>
        method === "GET" && path === `${TICKET}/pull-requests` ? [200, list([{ url }])] : undefined,
    );
    await renderPanel(false);
    const section = await screen.findByRole("region", { name: "Pull requests" });
    expect(await within(section).findByRole("link", { name: /example\/repo #7/ })).toHaveAttribute(
      "href",
      url,
    );
    expect(within(section).queryByRole("button", { name: "Attach PR" })).not.toBeInTheDocument();
    const labels = screen.getByTestId("factory-ticket-labels");
    expect(within(labels).getByText("approved: 0123456")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit labels" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit title: / })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit description" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Assignee" })).toBeNull();
    expect(
      within(screen.getByTestId("factory-ticket-assignee")).getByText("Engineer"),
    ).toBeVisible();
  });

  it("asks the person it waits on with one-click answers, and tells others whom it waits on", async () => {
    const ask = {
      reason: "question",
      question: "Which rollout?\nA. Factory only\nB. Everywhere\nRecommended: A",
      responders: ["ann.lee@example.com"],
      position: 3,
      raised_at: 1_700_000_050,
      raised_by_user_id: null,
      raised_by_session_id: "eng-1",
    };
    const recorded = serve({ labels: [{ key: "needs-human", value: "" }], ask });
    await renderPanel(true);
    const box = await screen.findByRole("region", { name: "Question for you" });
    await waitFor(() => expect(box).toHaveTextContent("from Engineer, for Owner"));
    expect(
      within(screen.getByTestId("factory-ticket-labels")).getByText("Needs you"),
    ).toBeVisible();
    const recommended = within(box).getByRole("button", { name: /A\. Factory only/ });
    expect(recommended).toHaveTextContent("Recommended");
    fireEvent.click(recommended);
    await waitFor(() =>
      expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([
        { text: "Decision: A. Factory only" },
      ]),
    );
    // Until the ticket shows the next ask, a second click can't post the answer again.
    expect(await within(box).findByRole("status")).toHaveTextContent("Answer posted.");
    expect(within(box).getByRole("button", { name: /B\. Everywhere/ })).toBeDisabled();
    cleanup();
    mocks.viewer = "cy@example.com";
    serve({ labels: [{ key: "needs-human", value: "" }], ask });
    await renderPanel(true);
    expect(screen.queryByRole("region", { name: "Question for you" })).toBeNull();
    expect(screen.getByTestId("factory-ticket-waiting")).toHaveTextContent(
      "Waiting on Ann Lee: Which rollout? A. Factory only B. Everywhere Recommended: A",
    );
    // A responder who may only read is told why there's nothing to click.
    cleanup();
    mocks.viewer = "ann.lee@example.com";
    serve({ labels: [{ key: "needs-human", value: "" }], ask });
    await renderPanel(false);
    const readOnly = await screen.findByRole("region", { name: "Question for you" });
    expect(readOnly).toHaveTextContent("Answering needs Editor access to this project.");
    expect(readOnly).toHaveTextContent("A. Factory only");
    expect(within(readOnly).queryByRole("button")).toBeNull();
  });

  it("shows a refused answer and lets the person answer again", async () => {
    let refuse = true;
    const ask = {
      reason: "question",
      question: "Which?\nA. Keep\nB. Drop",
      responders: ["ann.lee@example.com"],
      position: 3,
      raised_by_user_id: null,
      raised_by_session_id: "eng-1",
    };
    const recorded = serve({ labels: [{ key: "needs-human", value: "" }], ask }, (method, path) =>
      refuse && method === "POST" && path === `${TICKET}/comments`
        ? [500, { error: { message: "Try later" } }]
        : undefined,
    );
    await renderPanel(true);
    const box = await screen.findByRole("region", { name: "Question for you" });
    fireEvent.click(within(box).getByRole("button", { name: /A\. Keep/ }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("Try later");
    refuse = false;
    // A failed answer doesn't count as posted, so its buttons work again.
    const retry = within(box).getByRole("button", { name: /A\. Keep/ });
    expect(retry).toBeEnabled();
    fireEvent.click(retry);
    await waitFor(() => expect(writes(recorded, "POST", `${TICKET}/comments`)).toHaveLength(2));
    expect(await within(box).findByRole("status")).toHaveTextContent("Answer posted.");
  });

  it("offers no one-click answers for a sign-off ask, which only its label settles", async () => {
    serve({
      labels: [{ key: "needs-human", value: "" }],
      ask: {
        reason: "product-ok",
        question: "Ship the new flow? yes or no",
        responders: ["ann.lee@example.com"],
        raised_by_user_id: null,
        raised_by_session_id: "eng-1",
      },
    });
    await renderPanel(true);
    const box = await screen.findByRole("region", { name: "Decision needed" });
    expect(box).toHaveTextContent("It waits on the product-ok sign-off.");
    expect(box).toHaveTextContent("Ship the new flow? yes or no");
    expect(within(box).queryByRole("button")).toBeNull();
  });

  it("keeps an unsent comment across a reload, and posts it with Ctrl+Enter", async () => {
    serve({});
    await renderPanel(true);
    fireEvent.change(await screen.findByRole("textbox", { name: "Comment" }), {
      target: { value: "Half a thought" },
    });
    cleanup();
    const recorded = serve({});
    await renderPanel(true);
    const box = await screen.findByRole("textbox", { name: "Comment" });
    expect(box).toHaveValue("Half a thought");
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    await waitFor(() =>
      expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([{ text: "Half a thought" }]),
    );
    await waitFor(() => expect(box).toHaveValue(""));
    // A plain Enter is a new line, not a post.
    fireEvent.change(box, { target: { value: "Next" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(writes(recorded, "POST", `${TICKET}/comments`)).toHaveLength(1);
  });

  it("attaches from the empty PR section, keeps a rejected URL across reopening and leaves comments independent", async () => {
    let refused = true;
    let urls: string[] = [];
    const canonical = "https://github.com/example/repo/pull/7";
    const recorded = serve({}, (method, path) => {
      if (method === "GET" && path === `${TICKET}/pull-requests`) {
        return [200, list(urls.map((url) => ({ url })))];
      }
      if (method === "PATCH" && path === TICKET) {
        if (refused)
          return [
            400,
            { error: { code: "invalid_input", message: "Check the pull request URL." } },
          ];
        urls = [canonical];
        return [200, ticket()];
      }
      return undefined;
    });
    const client = await renderPanel(true);
    const comment = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(comment, { target: { value: "Unsent comment" } });
    const section = await screen.findByRole("region", { name: "Pull requests" });
    expect(section).toHaveTextContent("No pull requests attached.");
    fireEvent.click(within(section).getByRole("button", { name: "Attach PR" }));
    const input = within(section).getByRole("textbox", { name: "Pull request URL" });
    fireEvent.change(input, { target: { value: "https://example.test/not-a-pr" } });
    fireEvent.click(within(section).getByRole("button", { name: "Attach" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent(
      "Check the pull request URL.",
    );
    cleanup();
    await renderPanel(true, client);
    const reopened = await screen.findByRole("region", { name: "Pull requests" });
    const restored = within(reopened).getByRole("textbox", { name: "Pull request URL" });
    expect(restored).toHaveValue("https://example.test/not-a-pr");
    expect(within(reopened).getByRole("alert")).toHaveTextContent("Check the pull request URL.");
    expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("Unsent comment");
    const url = `${canonical}/files?view=1#diff`;
    fireEvent.change(restored, { target: { value: ` ${url} ` } });
    refused = false;
    fireEvent.keyDown(restored, { key: "Enter" });
    await waitFor(() => expect(within(reopened).queryByRole("form")).not.toBeInTheDocument());
    expect(await within(reopened).findByRole("link", { name: /example\/repo #7/ })).toHaveAttribute(
      "href",
      canonical,
    );
    expect(writes(recorded, "PATCH", TICKET)).toEqual([
      { outputs: [{ type: "pull_request", url: "https://example.test/not-a-pr" }] },
      { outputs: [{ type: "pull_request", url }] },
    ]);
    // An already listed URL still goes to the server, which owns deduplication.
    fireEvent.click(within(reopened).getByRole("button", { name: "Attach PR" }));
    fireEvent.change(within(reopened).getByRole("textbox"), { target: { value: canonical } });
    fireEvent.click(within(reopened).getByRole("button", { name: "Attach" }));
    await waitFor(() => expect(within(reopened).queryByRole("form")).not.toBeInTheDocument());
    expect(within(reopened).getAllByRole("link")).toHaveLength(1);
    expect(writes(recorded, "PATCH", TICKET)).toHaveLength(3);
    expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([]);
    const keptComment = screen.getByRole("textbox", { name: "Comment" });
    expect(keptComment).toHaveValue("Unsent comment");
    fireEvent.keyDown(keptComment, { key: "Enter", ctrlKey: true });
    await waitFor(() =>
      expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([{ text: "Unsent comment" }]),
    );
  });

  it.each([false, true])(
    "guards an attachment across remount, preserving newer comment text after success=%s",
    async (success) => {
      let finish!: (reply: Reply) => void;
      let defer = true;
      let attached = false;
      const url = "https://github.com/example/repo/pull/7";
      const recorded = serve({}, (method, path) => {
        if (method === "GET" && path === `${TICKET}/pull-requests`)
          return [200, list(attached ? [{ url }] : [])];
        if (method === "PATCH" && path === TICKET && defer)
          return new Promise<Reply>((resolve) => {
            finish = resolve;
          });
        return undefined;
      });
      const client = await renderPanel(true);
      const section = await screen.findByRole("region", { name: "Pull requests" });
      fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
        target: { value: "A thought" },
      });
      fireEvent.click(within(section).getByRole("button", { name: "Attach PR" }));
      fireEvent.change(within(section).getByRole("textbox"), { target: { value: url } });
      fireEvent.click(within(section).getByRole("button", { name: "Attach" }));
      await waitFor(() => expect(writes(recorded, "PATCH", TICKET)).toHaveLength(1));
      cleanup();
      await renderPanel(true, client);
      const reopened = await screen.findByRole("region", { name: "Pull requests" });
      expect(within(reopened).getByRole("textbox")).toHaveValue(url);
      expect(within(reopened).getByRole("textbox")).toHaveAttribute("readonly");
      expect(within(reopened).getByRole("button", { name: "Cancel" })).toBeDisabled();
      expect(within(reopened).getByRole("button", { name: "Attaching…" })).toBeDisabled();
      fireEvent.submit(within(reopened).getByRole("form"));
      fireEvent.change(screen.getByRole("textbox", { name: "Comment" }), {
        target: { value: "A newer thought" },
      });
      await act(async () => {
        attached = success;
        finish(success ? [200, ticket()] : [500, { error: { message: "Try later" } }]);
      });
      if (!success) {
        expect(await within(reopened).findByRole("alert")).toHaveTextContent("Try later");
        expect(within(reopened).getByRole("textbox")).toHaveValue(url);
        expect(writes(recorded, "PATCH", TICKET)).toHaveLength(1);
        defer = false;
        attached = true;
        fireEvent.click(within(reopened).getByRole("button", { name: "Attach" }));
      }
      await waitFor(() => expect(within(reopened).queryByRole("form")).not.toBeInTheDocument());
      expect(
        await within(reopened).findByRole("link", { name: /example\/repo #7/ }),
      ).toHaveAttribute("href", url);
      expect(writes(recorded, "PATCH", TICKET)).toEqual(
        Array.from({ length: success ? 1 : 2 }, () => ({
          outputs: [{ type: "pull_request", url }],
        })),
      );
      expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([]);
      cleanup();
      await renderPanel(true, client);
      const completed = await screen.findByRole("region", { name: "Pull requests" });
      fireEvent.click(within(completed).getByRole("button", { name: "Attach PR" }));
      expect(within(completed).getByRole("textbox")).toHaveValue("");
      expect(screen.getByRole("textbox", { name: "Comment" })).toHaveValue("A newer thought");
    },
  );

  it.each([false, true])(
    "returns focus after deferred attachment unless it moved to the comment (%s)",
    async (moved) => {
      let finish!: (reply: Reply) => void;
      serve({}, (method, path) =>
        method === "PATCH" && path === TICKET
          ? new Promise<Reply>((resolve) => {
              finish = resolve;
            })
          : undefined,
      );
      await renderPanel(true);
      const comment = screen.getByRole("textbox", { name: "Comment" });
      fireEvent.change(comment, { target: { value: "Unposted thought" } });
      const section = await screen.findByRole("region", { name: "Pull requests" });
      const trigger = within(section).getByRole("button", { name: "Attach PR" });
      fireEvent.click(trigger);
      const input = within(section).getByRole("textbox");
      fireEvent.change(input, { target: { value: "https://github.com/example/repo/pull/7" } });
      input.focus();
      fireEvent.keyDown(input, { key: "Enter" });
      expect(await within(section).findByRole("button", { name: "Attaching…" })).toBeDisabled();
      if (moved) comment.focus();
      await act(async () => {
        finish([200, ticket()]);
      });
      await waitFor(() => expect(within(section).queryByRole("form")).not.toBeInTheDocument());
      await waitFor(() => expect(moved ? comment : trigger).toHaveFocus());
      expect(comment).toHaveValue("Unposted thought");
    },
  );

  it("suggests the project's roles after @, and picks one with Enter", async () => {
    serve({});
    await renderPanel(true);
    const box = await screen.findByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @eng" } });
    const roles = await screen.findByRole("listbox", { name: "Roles to mention" });
    expect(
      within(roles)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["EEngineer"]);
    expect(box).toHaveAttribute("aria-activedescendant", within(roles).getByRole("option").id);
    // Enter picks the role rather than posting the comment.
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Engineer ");
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("posts a comment once, however often Ctrl+Enter is pressed while it's posting, even after reopening", async () => {
    let finish!: (reply: Reply) => void;
    const recorded = serve({}, (method, path) =>
      method === "POST" && path === `${TICKET}/comments`
        ? new Promise<Reply>((resolve) => {
            finish = resolve;
          })
        : undefined,
    );
    const client = await renderPanel(true);
    const first = await screen.findByRole("textbox", { name: "Comment" });
    fireEvent.change(first, { target: { value: "Only once" } });
    fireEvent.keyDown(first, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(writes(recorded, "POST", `${TICKET}/comments`)).toHaveLength(1));
    fireEvent.keyDown(first, { key: "Enter", ctrlKey: true });
    // Closing and reopening the panel brings the comment back, still posting.
    cleanup();
    await renderPanel(true, client);
    const box = await screen.findByRole("textbox", { name: "Comment" });
    expect(box).toHaveValue("Only once");
    expect(screen.getByRole("button", { name: "Posting…" })).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    await act(async () => {
      finish([200, { ticket: ticket(), comment: {} }]);
    });
    await waitFor(() => expect(box).toHaveValue(""));
    // Every press has been handled by now, so a second post would have been recorded.
    expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([{ text: "Only once" }]);
  });

  it("takes the person an ask waits on to the comment box to reply in their own words", async () => {
    const ask = {
      reason: "question",
      question: "Which rollout?\nA. Factory only\nB. Everywhere",
      responders: ["ann.lee@example.com"],
      position: 3,
      raised_at: 1_700_000_050,
      raised_by_user_id: null,
      raised_by_session_id: "eng-1",
    };
    const recorded = serve({ labels: [{ key: "needs-human", value: "" }], ask });
    await renderPanel(true);
    const box = await screen.findByRole("region", { name: "Question for you" });
    fireEvent.click(within(box).getByRole("button", { name: "Or reply in your own words" }));
    const comment = screen.getByRole("textbox", { name: "Comment" });
    expect(comment).toHaveFocus();
    // The reply goes as written, with no answer prefix.
    fireEvent.change(comment, { target: { value: "Factory only, but not before Friday" } });
    fireEvent.keyDown(comment, { key: "Enter", ctrlKey: true });
    await waitFor(() =>
      expect(writes(recorded, "POST", `${TICKET}/comments`)).toEqual([
        { text: "Factory only, but not before Friday" },
      ]),
    );
  });

  it.each([
    [403, "drops", 0],
    [401, "keeps, for after signing in again,", 2],
  ])(
    "on a %i reading the ticket, %s its unsent comment and PR URL",
    async (status, _what, kept) => {
      let refused = false;
      serve({}, (method, path) =>
        refused && method === "GET" && path === TICKET
          ? [status, { error: { message: "No" } }]
          : undefined,
      );
      const client = await renderPanel(true);
      fireEvent.change(await screen.findByRole("textbox", { name: "Comment" }), {
        target: { value: "Half a thought" },
      });
      const section = await screen.findByRole("region", { name: "Pull requests" });
      fireEvent.click(within(section).getByRole("button", { name: "Attach PR" }));
      fireEvent.change(within(section).getByRole("textbox"), {
        target: { value: "https://github.com/example/repo/pull/7" },
      });
      const drafts = () =>
        Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"));
      expect(drafts()).toHaveLength(2);
      refused = true;
      await act(() => client.invalidateQueries({ queryKey: ["factory"] }));
      expect(await screen.findByText("Couldn’t load this ticket.")).toBeInTheDocument();
      await waitFor(() => expect(drafts()).toHaveLength(kept));
    },
  );

  it("shows each role's actual session status and marks the one awaiting a response", async () => {
    serve(
      {
        labels: [{ key: "needs-human", value: "" }],
        ask: {
          reason: "question",
          question: "Ok?",
          responders: ["owner@example.com"],
          raised_by_user_id: null,
          raised_by_session_id: "eng-1",
        },
      },
      (method, path) => {
        if (path === "/v1/sessions/lead-1") {
          return [200, { id: "lead-1", title: "Lead", status: "running", labels: {} }];
        }
        if (path === "/v1/sessions/eng-1") {
          return [200, { id: "eng-1", title: "Engineer", status: "idle", labels: {} }];
        }
        if (path === `${TICKET}/sessions` && method === "GET") {
          return [200, list([{ session_id: "other-1", involvement: "Reviewed it" }])];
        }
        if (path === "/v1/sessions/other-1") return [403, { error: { message: "Forbidden" } }];
        return undefined;
      },
    );
    await renderPanel(false);
    const roles = await screen.findByRole("region", { name: "Roles and sessions" });
    const cards = () => within(roles).getAllByTestId("factory-role-card");
    await waitFor(() => expect(cards()).toHaveLength(3));
    const [lead, linked, asker] = cards();
    expect(lead).toHaveTextContent("LeadCoordinates work and handles questions");
    await waitFor(() => expect(lead).toHaveTextContent("RunningOpen chat"));
    // A session the viewer can't read shows as unavailable, not with a guessed status.
    await waitFor(() => expect(linked).toHaveTextContent("Reviewed itUnavailableOpen chat"));
    expect(linked).toHaveAttribute("href", `/projects/Payments?ticket=${TICKET_ID}&chat=other-1`);
    await waitFor(() =>
      expect(asker).toHaveTextContent("EngineerAsked the open questionIdleRespond"),
    );
  });

  it("opens a role's full session on phones, where no chat fits beside the ticket", async () => {
    mocks.phone = true;
    serve({});
    await renderPanel(false);
    const roles = await screen.findByRole("region", { name: "Roles and sessions" });
    expect(await within(roles).findByRole("link", { name: /Lead/ })).toHaveAttribute(
      "href",
      "/c/lead-1",
    );
  });

  it("pages related tickets, keeping the first page through a failed next one", async () => {
    let nextFails = true;
    const recorded = serve(
      { related_ids: [RELATED_ID, "33333333333333334444444444444444"] },
      (_method, path) => {
        if (path !== `${TICKET}/related`) return undefined;
        const page = recorded.at(-1)?.query ?? "";
        if (!page.includes("after=")) {
          return [
            200,
            {
              object: "list",
              data: [ticket({ id: RELATED_ID, title: "Sign-in timeout", stage_id: "done" })],
              next_cursor: RELATED_ID,
            },
          ];
        }
        if (nextFails) return [500, { error: { message: "Busy" } }];
        return [
          200,
          list([
            ticket({
              id: "33333333333333334444444444444444",
              title: "Session cookie",
              stage_id: "open",
            }),
          ]),
        ];
      },
    );
    await renderPanel(false);
    const related = await screen.findByRole("region", { name: "Related tickets" });
    expect(await within(related).findByRole("link", { name: /Sign-in timeout/ })).toBeVisible();
    fireEvent.click(within(related).getByRole("button", { name: "Load more related tickets" }));
    expect(await within(related).findByRole("alert")).toHaveTextContent(
      "Couldn’t load related tickets.",
    );
    expect(within(related).getByRole("link", { name: /Sign-in timeout/ })).toBeVisible();
    nextFails = false;
    fireEvent.click(within(related).getByRole("button", { name: "Try again" }));
    expect(await within(related).findByRole("link", { name: /Session cookie/ })).toBeVisible();
    expect(within(related).getByRole("link", { name: /Sign-in timeout/ })).toBeVisible();
    expect(
      recorded
        .filter((request) => request.path === `${TICKET}/related`)
        .map((request) => request.query),
    ).toEqual(["?limit=50", `?after=${RELATED_ID}&limit=50`, `?after=${RELATED_ID}&limit=50`]);
  });

  it("lists related tickets with their stage, each opening in the panel", async () => {
    serve({ related_ids: [RELATED_ID] }, (_method, path) => {
      if (path === `${TICKET}/related`) {
        return [
          200,
          list([ticket({ id: RELATED_ID, title: "Sign-in timeout", stage_id: "done" })]),
        ];
      }
      return undefined;
    });
    await renderPanel(false);
    const related = await screen.findByRole("region", { name: "Related tickets" });
    const link = await within(related).findByRole("link", { name: /Sign-in timeout/ });
    expect(link).toHaveTextContent("Done");
    expect(link).toHaveAttribute("href", `/projects/Payments?ticket=${RELATED_ID}`);
  });
});
