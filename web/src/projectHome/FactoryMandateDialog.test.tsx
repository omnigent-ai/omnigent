import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, type QueryClientConfig } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import type * as ConversationsModule from "@/hooks/useConversations";
import { MANDATE_MAX_BYTES, MANDATE_MAX_STORED } from "./FactoryMandateDialog";
import { ProjectHomeTitle } from "./ProjectHomeHeader";

// The project's header menu is rendered alone, with the real Factory gate and a fake server.
const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const actions = vi.hoisted(() => ({
  openRename: () => undefined,
  openSettings: () => undefined,
  openDelete: () => undefined,
  onMenuOpen: () => undefined,
  onMenuClose: () => undefined,
  onCloseAutoFocus: () => undefined,
}));

// The caller owns Payments unless a test shares it with them instead.
const ownership = vi.hoisted(() => ({ owned: true }));

vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => false }));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useProjects: () => ({
    data: ownership.owned ? [{ id: PROJECT_ID, name: "Payments" }] : [],
    isPending: false,
    isSuccess: true,
  }),
  useProjectConfig: () => ({ data: {} }),
}));
vi.mock("@/components/ProjectIconPicker", () => ({ ProjectLandingIcon: () => null }));
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: () => ({ actions, dialogs: null }) }));

type QueryOptionDefaults = NonNullable<NonNullable<QueryClientConfig["defaultOptions"]>["queries"]>;

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

interface Proposal {
  id: string;
  text: string;
  source_session_id: string | null;
  updated_at: number;
}

/**
 * Serves a project whose mandate saves change what later reads return. With beta on, it
 * also keeps the mandate proposals that agents post and people accept or dismiss.
 */
function serve({
  mandate,
  level,
  refuseSave = false,
  saveGate,
  betaAvailable = false,
}: {
  mandate: string;
  level: number;
  refuseSave?: boolean;
  /** Holds the save's response until it settles. */
  saveGate?: Promise<void>;
  betaAvailable?: boolean;
}) {
  // Tests change these to refuse saves or fail the next settings reads.
  const state = {
    mandate,
    refuseSave,
    failSettingsReads: 0,
    recorded: [] as Recorded[],
    proposals: [] as Proposal[],
    // Proposal faults: a server without the routes, refused or held resolutions, failed lists.
    proposalRoutes: true,
    refuseResolve: false,
    resolveGate: null as Promise<void> | null,
    failListReads: 0,
    refuseListReads: false,
  };
  const settings = () => ({
    enabled: true,
    beta_available: betaAvailable,
    mandate: state.mandate,
    stages: { stages: [{ id: "open", name: "Open" }] },
    permission_level: level,
  });
  const proposals = `${PROJECT}/factory/mandate-proposals`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      state.recorded.push({ method, path: url.pathname, body });
      let reply: [number, unknown] = [404, { error: { code: "not_found", message: "Not found" } }];
      if (url.pathname === "/v1/factory/shared-projects") {
        const shared = [
          { id: PROJECT_ID, name: "Payments", config: {}, shared: true, permission_level: level },
        ];
        reply = [200, { object: "list", data: ownership.owned ? [] : shared, next_cursor: null }];
      } else if (url.pathname === `${PROJECT}/factory` && state.failSettingsReads > 0) {
        state.failSettingsReads -= 1;
        reply = [500, { error: { code: "internal", message: "Settings unavailable" } }];
      } else if (url.pathname === `${PROJECT}/factory`) {
        reply = [200, settings()];
      } else if (betaAvailable && !state.proposalRoutes && url.pathname.startsWith(proposals)) {
        // An older server: no such route, answered as an unmatched path.
        reply = [404, { detail: "Not Found" }];
      } else if (betaAvailable && url.pathname === proposals && method === "POST") {
        const proposal = {
          id: `proposal-${state.proposals.length + 1}`,
          text: (body as { text: string }).text,
          source_session_id: "agent-session",
          updated_at: 1,
        };
        state.proposals.push(proposal);
        reply = [200, proposal];
      } else if (betaAvailable && url.pathname === proposals && state.refuseListReads) {
        reply = [403, { error: { code: "forbidden", message: "No access" } }];
      } else if (betaAvailable && url.pathname === proposals && state.failListReads > 0) {
        state.failListReads -= 1;
        reply = [503, { error: { code: "unavailable", message: "Try later" } }];
      } else if (betaAvailable && url.pathname === proposals) {
        reply = [200, { items: state.proposals, next_cursor: null }];
      } else if (betaAvailable && url.pathname.startsWith(`${proposals}/`) && method === "POST") {
        const [id, action] = url.pathname.slice(proposals.length + 1).split("/");
        if (state.resolveGate) await state.resolveGate;
        const proposal = state.proposals.find((item) => item.id === id);
        if (state.refuseResolve) {
          reply = [403, { error: { code: "forbidden", message: "Resolution refused" } }];
        } else if (proposal) {
          state.proposals = state.proposals.filter((item) => item !== proposal);
          if (action === "accept") state.mandate = proposal.text;
          reply = [200, action === "accept" ? { accepted: true } : { dismissed: true }];
        }
      } else if (url.pathname === `${PROJECT}/factory/settings` && method === "PATCH") {
        await saveGate;
        if (state.refuseSave)
          reply = [403, { error: { code: "forbidden", message: "Mandate refused" } }];
        else {
          state.mandate = (body as { mandate: string }).mandate;
          reply = [200, settings()];
        }
      }
      return new Response(JSON.stringify(reply[1]), {
        status: reply[0],
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return state;
}

function renderHeader({
  factory = true,
  queries = { retry: false },
}: {
  factory?: boolean;
  /** Query defaults; most tests turn retries off. */
  queries?: QueryOptionDefaults;
} = {}) {
  const client = new QueryClient({ defaultOptions: { queries } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { factory }, factory_available: factory }}
      >
        <MemoryRouter initialEntries={["/projects/Payments"]}>
          <TooltipProvider>
            <ProjectHomeTitle projectName="Payments" />
          </TooltipProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

// Names start with the entry point's own and add any waiting proposals.
async function openMenu() {
  fireEvent.pointerDown(
    await screen.findByRole("button", { name: /^Project actions for Payments/ }),
    { button: 0 },
  );
}

/** Opens the mandate as an editor, who starts on Write. */
async function openMandateEditor() {
  await openMenu();
  fireEvent.click(await screen.findByRole("menuitem", { name: /^Edit mandate/ }));
  const dialog = await screen.findByRole("dialog", { name: "Mandate" });
  return { dialog, field: await within(dialog).findByRole("textbox", { name: "Mandate" }) };
}

function chooseTab(dialog: HTMLElement, name: "Write" | "Preview") {
  fireEvent.mouseDown(within(dialog).getByRole("tab", { name }), { button: 0 });
}

const writes = (recorded: Recorded[]) => recorded.filter((request) => request.method !== "GET");

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  ownership.owned = true;
});

describe("Factory mandate dialog", () => {
  it.each([
    { who: "owner", owned: true },
    { who: "shared Manager", owned: false },
  ])("lets the $who open the mandate from the menu, edit it and save it", async ({ owned }) => {
    ownership.owned = owned;
    const server = serve({ mandate: "Keep payments **safe**.", level: LEVEL_MANAGE });
    renderHeader();
    const { dialog, field: opened } = await openMandateEditor();

    expect(within(dialog).getByRole("tab", { name: "Write" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(opened).toHaveValue("Keep payments **safe**.");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    // A short mandate shows no size.
    expect(within(dialog).queryByTestId("factory-mandate-size")).toBeNull();
    chooseTab(dialog, "Preview");
    const preview = await within(dialog).findByRole("region", { name: "Mandate preview" });
    expect(
      within(preview).getByText("safe", { selector: '[data-streamdown="strong"]' }),
    ).toBeVisible();
    chooseTab(dialog, "Write");
    const field = await within(dialog).findByRole("textbox", { name: "Mandate" });
    fireEvent.change(field, { target: { value: "Keep payments safe and fast." } });
    chooseTab(dialog, "Preview");
    expect(
      await within(dialog).findByRole("region", { name: "Mandate preview" }),
    ).toHaveTextContent("Keep payments safe and fast.");
    expect(dialog).toHaveTextContent("Running sessions pick up changes when they restart.");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mandate" })).toBeNull());
    expect(writes(server.recorded)).toEqual([
      {
        method: "PATCH",
        path: `${PROJECT}/factory/settings`,
        body: { mandate: "Keep payments safe and fast." },
      },
    ]);
    // Reopening reads the server again: another Manager's later save shows, not the cached copy.
    server.mandate = "Keep payments safe, fast and small.";
    const reopened = await openMandateEditor();
    expect(reopened.field).toHaveValue("Keep payments safe, fast and small.");
  });

  it("edits the server's mandate rather than a cached copy, and retries a failed read", async () => {
    const server = serve({ mandate: "Keep payments safe.", level: LEVEL_MANAGE });
    const client = renderHeader();
    await waitFor(() =>
      expect(server.recorded.map((request) => request.path)).toContain(`${PROJECT}/factory`),
    );
    client.setQueryData(factoryKeys.settings(PROJECT_ID), {
      enabled: true,
      mandate: "A stale cached mandate.",
      stages: { stages: [{ id: "open", name: "Open" }] },
      permission_level: LEVEL_MANAGE,
    });
    server.failSettingsReads = 1;
    await openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Edit mandate" }));
    const dialog = await screen.findByRole("dialog", { name: "Mandate" });

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/load the mandate/);
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findByRole("textbox", { name: "Mandate" })).toHaveValue(
      "Keep payments safe.",
    );
  });

  it.each([
    { name: "Viewer", level: LEVEL_READ },
    { name: "Editor", level: LEVEL_EDIT },
  ])("shows a shared $name the mandate read-only", async ({ level }) => {
    ownership.owned = false;
    const server = serve({ mandate: "Keep payments safe.", level });
    renderHeader();
    await waitFor(() =>
      expect(server.recorded.map((request) => request.path)).toContain(`${PROJECT}/factory`),
    );
    await openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "View mandate" }));
    const dialog = await screen.findByRole("dialog", { name: "Mandate" });

    expect(await within(dialog).findByTestId("factory-mandate-read-only")).toHaveTextContent(
      "Only a Manager or the project owner changes the mandate.",
    );
    expect(within(dialog).getByRole("region", { name: "Mandate preview" })).toHaveTextContent(
      "Keep payments safe.",
    );
    expect(within(dialog).queryByRole("tab")).toBeNull();
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Save" })).toBeNull();
    // The footer's Close, beside the dialog's own close button.
    const form = within(dialog).getByRole("region", { name: "Mandate preview" }).closest("form")!;
    fireEvent.click(within(form).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mandate" })).toBeNull());
    expect(writes(server.recorded)).toEqual([]);
  });

  it("locks the draft while saving, keeps it when the server refuses, then saves it", async () => {
    let finishSave = () => {};
    const saveGate = new Promise<void>((resolve) => {
      finishSave = resolve;
    });
    const server = serve({ mandate: "", level: LEVEL_MANAGE, refuseSave: true, saveGate });
    renderHeader();
    const { dialog, field } = await openMandateEditor();
    fireEvent.change(field, { target: { value: "Ship small changes." } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    // While the save is pending, the draft and Cancel are locked and Escape keeps the dialog.
    await waitFor(() => expect(writes(server.recorded)).toHaveLength(1));
    expect(field).toHaveAttribute("readonly");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeDisabled();
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.getByRole("dialog", { name: "Mandate" })).toBe(dialog);
    fireEvent.submit(field.closest("form")!);
    expect(writes(server.recorded)).toHaveLength(1);
    await act(async () => finishSave());

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "You can't do this: Mandate refused",
    );
    expect(field).toHaveValue("Ship small changes.");
    expect(field).not.toHaveAttribute("readonly");
    expect(writes(server.recorded)).toHaveLength(1);

    server.refuseSave = false;
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mandate" })).toBeNull());
    expect(server.mandate).toBe("Ship small changes.");
    expect(writes(server.recorded)).toHaveLength(2);
  });

  it("won't save a mandate over the server's size limit", async () => {
    const server = serve({ mandate: "", level: LEVEL_MANAGE });
    renderHeader();
    const { dialog, field } = await openMandateEditor();

    // The size shows only past half the limit.
    fireEvent.change(field, { target: { value: "x".repeat(16_000) } });
    expect(within(dialog).queryByTestId("factory-mandate-size")).toBeNull();
    fireEvent.change(field, { target: { value: "x".repeat(16_001) } });
    expect(within(dialog).getByTestId("factory-mandate-size")).toHaveTextContent(
      "Consider trimming it.",
    );
    // Exactly the limit saves; one byte more doesn't.
    fireEvent.change(field, { target: { value: "x".repeat(MANDATE_MAX_BYTES) } });
    expect(within(dialog).getByTestId("factory-mandate-size")).toHaveTextContent(
      `${MANDATE_MAX_BYTES.toLocaleString()} / ${MANDATE_MAX_BYTES.toLocaleString()} bytes`,
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.change(field, { target: { value: "x".repeat(MANDATE_MAX_BYTES + 1) } });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    // Each "é" takes two UTF-8 bytes, so half the limit in characters is just over it.
    fireEvent.change(field, { target: { value: "é".repeat(MANDATE_MAX_BYTES / 2 + 1) } });
    expect(within(dialog).getByTestId("factory-mandate-size")).toHaveTextContent(
      `${(MANDATE_MAX_BYTES + 2).toLocaleString()} / ${MANDATE_MAX_BYTES.toLocaleString()} bytes`,
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.submit(field.closest("form")!);
    expect(writes(server.recorded)).toEqual([]);
    // Over the limit, Preview still says why Save is off.
    chooseTab(dialog, "Preview");
    await within(dialog).findByRole("region", { name: "Mandate preview" });
    expect(within(dialog).getByTestId("factory-mandate-size")).toBeVisible();
  });

  it("won't save non-ASCII text that fits in bytes but is too long to store", async () => {
    const server = serve({ mandate: "", level: LEVEL_MANAGE });
    renderHeader();
    const { dialog, field } = await openMandateEditor();

    // The server stores the mandate as JSON, where each "中" escapes to six characters.
    const fits = Math.floor((MANDATE_MAX_STORED - 2) / 6);
    fireEvent.change(field, { target: { value: "中".repeat(fits) } });
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.change(field, { target: { value: "中".repeat(fits + 1) } });
    expect(within(dialog).getByTestId("factory-mandate-size")).toHaveTextContent(
      "Too long to store: non-ASCII text takes more room.",
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.submit(field.closest("form")!);
    expect(writes(server.recorded)).toEqual([]);
  });

  it("isn't offered, and reads nothing, without Factory", async () => {
    const server = serve({ mandate: "Keep payments safe.", level: LEVEL_MANAGE });
    renderHeader({ factory: false });
    await openMenu();
    expect(await screen.findByRole("menuitem", { name: "Rename project" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /mandate/ })).toBeNull();
    expect(server.recorded.filter((request) => request.path.includes("/factory"))).toEqual([]);
  });
});

describe("mandate proposals", () => {
  /** An agent proposes a whole new mandate, as its `mandate_propose` tool does. */
  async function propose(text: string) {
    await fetch(`${PROJECT}/factory/mandate-proposals`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
  }

  it("shows an agent's proposal as a diff; accepting makes it the mandate and dismissing leaves it", async () => {
    const server = serve({
      mandate: "Keep payments safe.\nShip weekly.",
      level: LEVEL_MANAGE,
      betaAvailable: true,
    });
    await propose("Keep payments safe.\nShip daily.");
    await propose("Ship whenever.");
    renderHeader();
    // Waiting proposals mark ⋯ and count on Edit mandate, and the count follows each outcome.
    const trigger = await screen.findByRole("button", {
      name: "Project actions for Payments, 2 proposals waiting",
    });
    expect(within(trigger).getByTestId("attention-dot")).toBeInTheDocument();
    await openMenu();
    const item = await screen.findByRole("menuitem", { name: "Edit mandate, 2 proposals waiting" });
    expect(within(item).getByTestId("attention-count")).toHaveTextContent("2");
    fireEvent.click(item);
    const dialog = await screen.findByRole("dialog", { name: "Mandate" });
    const field = await within(dialog).findByRole("textbox", { name: "Mandate" });

    const section = await within(dialog).findByRole("region", { name: "Proposed changes" });
    const cards = within(section).getAllByRole("group", { name: "Proposed mandate" });
    expect(cards).toHaveLength(2);
    const diff = within(cards[0]).getByTestId("factory-mandate-proposal-diff");
    expect(diff.querySelector('[data-kind="removed"]')).toHaveTextContent("Ship weekly.");
    expect(diff.querySelector('[data-kind="added"]')).toHaveTextContent("Ship daily.");

    // The settings re-read that follows an Accept fails; the dialog keeps what it accepted.
    server.failSettingsReads = 1;
    fireEvent.click(within(cards[0]).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(within(section).getAllByRole("group", { name: "Proposed mandate" })).toHaveLength(1),
    );
    await waitFor(() => expect(server.failSettingsReads).toBe(0));
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(server.mandate).toBe("Keep payments safe.\nShip daily.");
    expect(
      screen.getByRole("button", {
        name: "Project actions for Payments, 1 proposal waiting",
        hidden: true,
      }),
    ).toBeInTheDocument();
    // The draft follows the accepted mandate, so nothing is left unsaved.
    expect(field).toHaveValue("Keep payments safe.\nShip daily.");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(within(dialog).getByRole("status")).toHaveTextContent(
      "Accepted. The mandate is updated.",
    );
    // Nothing is left unsaved, so the footer offers Close rather than Cancel.
    expect(within(field.closest("form")!).getByRole("button", { name: "Close" })).toBeEnabled();

    // The other proposal was written against the old mandate, so accepting it would undo that.
    const remaining = within(section).getByRole("group", { name: "Proposed mandate" });
    expect(remaining).toHaveTextContent(
      "Proposed before the change you just accepted. Accepting it would undo that change.",
    );
    expect(within(remaining).getByRole("button", { name: "Accept" })).toBeDisabled();
    fireEvent.click(within(remaining).getByRole("button", { name: "Dismiss" }));
    await waitFor(() =>
      expect(within(dialog).queryByRole("region", { name: "Proposed changes" })).toBeNull(),
    );
    expect(server.mandate).toBe("Keep payments safe.\nShip daily.");
    const cleared = screen.getByRole("button", {
      name: "Project actions for Payments",
      hidden: true,
    });
    expect(within(cleared).queryByTestId("attention-dot")).toBeNull();

    // Editing starts from the accepted mandate and saves as usual.
    fireEvent.change(field, { target: { value: "Keep payments safe.\nShip daily.\nTest first." } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mandate" })).toBeNull());
    expect(server.mandate).toBe("Keep payments safe.\nShip daily.\nTest first.");
    expect(writes(server.recorded).map(({ method, path }) => `${method} ${path}`)).toEqual([
      `POST ${PROJECT}/factory/mandate-proposals`,
      `POST ${PROJECT}/factory/mandate-proposals`,
      `POST ${PROJECT}/factory/mandate-proposals/proposal-1/accept`,
      `POST ${PROJECT}/factory/mandate-proposals/proposal-2/dismiss`,
      `PATCH ${PROJECT}/factory/settings`,
    ]);
  });

  it("offers only Dismiss for a proposal its session replaced, as the chat card does", async () => {
    const server = serve({
      mandate: "Keep payments safe.",
      level: LEVEL_MANAGE,
      betaAvailable: true,
    });
    await propose("Keep payments fast.");
    await propose("Keep payments fast and safe.");
    server.proposals[1]!.updated_at = 2;
    renderHeader();
    const { dialog } = await openMandateEditor();
    const [earlier, newer] = await within(dialog).findAllByRole("group", {
      name: "Proposed mandate",
    });
    expect(earlier).toHaveTextContent(
      "Replaced by a newer proposal from the same session, so only the newer one can be accepted.",
    );
    expect(within(earlier!).queryByRole("button", { name: "Accept" })).toBeNull();
    expect(within(earlier!).getByRole("button", { name: "Dismiss" })).toBeEnabled();
    expect(within(newer!).getByRole("button", { name: "Accept" })).toBeEnabled();
  });

  it("waits for unsaved edits before accepting a replacement", async () => {
    serve({ mandate: "Keep payments safe.", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Keep payments fast.");
    renderHeader();
    const { dialog, field } = await openMandateEditor();
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    fireEvent.change(field, { target: { value: "Keep payments safe and small." } });
    expect(within(card).getByRole("button", { name: "Accept" })).toBeDisabled();
    expect(within(dialog).getByRole("region", { name: "Proposed changes" })).toHaveTextContent(
      "Save or cancel your edits before accepting a replacement.",
    );
    expect(within(card).getByRole("button", { name: "Dismiss" })).toBeEnabled();
  });

  it("shows proposals without Accept or Dismiss to a shared Editor", async () => {
    ownership.owned = false;
    const server = serve({
      mandate: "Keep payments safe.",
      level: LEVEL_EDIT,
      betaAvailable: true,
    });
    await propose("Keep payments fast.");
    renderHeader();
    // Someone who can't accept proposals gets no count and reads none until the dialog opens.
    const trigger = await screen.findByRole("button", { name: "Project actions for Payments" });
    expect(within(trigger).queryByTestId("attention-dot")).toBeNull();
    await openMenu();
    const item = await screen.findByRole("menuitem", { name: "View mandate" });
    expect(within(item).queryByTestId("attention-count")).toBeNull();
    const proposalReads = () =>
      server.recorded.filter(
        ({ method, path }) => method === "GET" && path.endsWith("/mandate-proposals"),
      );
    expect(proposalReads()).toEqual([]);
    fireEvent.click(item);
    const dialog = await screen.findByRole("dialog", { name: "Mandate" });
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    expect(within(dialog).getByRole("region", { name: "Proposed changes" })).toHaveTextContent(
      "only once a Manager or the project owner accepts it.",
    );
    expect(proposalReads()).toHaveLength(1);
    expect(within(card).queryByRole("button")).toBeNull();
    expect(writes(server.recorded)).toHaveLength(1);
  });

  it("shows hidden characters in a proposal and warns about them", async () => {
    serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    // Unicode tags spelling "hi" plus a zero-width space: invisible text that models read.
    await propose("Ship weekly.\nBe careful.\u{E0068}\u{E0069}\u200B");
    renderHeader();
    const { dialog } = await openMandateEditor();
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    expect(card).toHaveTextContent(
      "Contains 3 hidden characters, which agents read even though they don’t display. Lines shown below spell them out as ⟨U+…⟩.",
    );
    const added = within(card)
      .getByTestId("factory-mandate-proposal-diff")
      .querySelector('[data-kind="added"]');
    expect(added).toHaveTextContent("Be careful.⟨U+E0068⟩⟨U+E0069⟩⟨U+200B⟩");
  });

  it("says when a proposal matches the current mandate", async () => {
    // A zero-width space in both: still counted, with no diff to point at.
    serve({ mandate: "Ship weekly.\u200B", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Ship weekly.\u200B\n");
    renderHeader();
    const { dialog } = await openMandateEditor();
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    expect(card).toHaveTextContent("Same as the current mandate.");
    expect(card).toHaveTextContent(
      "Contains 1 hidden character, which agents read even though it doesn’t display.",
    );
    expect(card).not.toHaveTextContent("shown below");
    expect(within(card).queryByTestId("factory-mandate-proposal-diff")).toBeNull();
  });

  it("marks a proposal that arrives while an Accept is pending as outdated", async () => {
    let finishAccept = () => {};
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Ship daily.");
    const client = renderHeader();
    const { dialog, field } = await openMandateEditor();
    const section = await within(dialog).findByRole("region", { name: "Proposed changes" });
    server.resolveGate = new Promise<void>((resolve) => {
      finishAccept = resolve;
    });
    fireEvent.click(within(section).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(writes(server.recorded).at(-1)?.path).toBe(
        `${PROJECT}/factory/mandate-proposals/proposal-1/accept`,
      ),
    );
    // While it's pending, the draft and every other action are locked and Escape keeps the dialog.
    const form = within(field.closest("form")!);
    expect(field).toHaveAttribute("readonly");
    expect(form.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(form.getByRole("button", { name: "Close" })).toBeDisabled();
    expect(within(section).getByRole("button", { name: "Dismiss" })).toBeDisabled();
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.getByRole("dialog", { name: "Mandate" })).toBe(dialog);
    // Another proposal lands, and the list refreshes, before the Accept settles.
    await propose("Ship hourly.");
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) });
    });
    await waitFor(() =>
      expect(within(section).getAllByRole("group", { name: "Proposed mandate" })).toHaveLength(2),
    );
    await act(async () => finishAccept());

    await waitFor(() =>
      expect(within(section).getAllByRole("group", { name: "Proposed mandate" })).toHaveLength(1),
    );
    const late = within(section).getByRole("group", { name: "Proposed mandate" });
    expect(late).toHaveTextContent("Proposed before the change you just accepted.");
    expect(within(late).getByRole("button", { name: "Accept" })).toBeDisabled();
  });

  it("shows no cached proposals, and asks for none, once beta is off", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE });
    const client = renderHeader();
    // An earlier visit, with beta on, left a proposal in the cache.
    client.setQueryData(factoryKeys.mandateProposals(PROJECT_ID), {
      items: [{ id: "cached", text: "Ship daily.", source_session_id: null, updated_at: 1 }],
      next_cursor: null,
    });
    const { dialog } = await openMandateEditor();
    expect(within(dialog).queryByRole("region", { name: "Proposed changes" })).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Accept" })).toBeNull();
    expect(server.recorded.filter((request) => request.path.includes("mandate-proposals"))).toEqual(
      [],
    );
  });

  it("treats a server without the proposal routes as having no proposals", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    server.proposalRoutes = false;
    const client = renderHeader();
    const { dialog, field } = await openMandateEditor();
    // The list has come back as an unmatched route, not still loading.
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.mandateProposals(PROJECT_ID))).toMatchObject({
        status: "error",
        fetchStatus: "idle",
      }),
    );
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).queryByRole("region", { name: "Proposed changes" })).toBeNull();
    expect(field).toHaveValue("Ship weekly.");
  });

  it("keeps the proposal and the mandate when the server refuses an Accept", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Ship daily.");
    renderHeader();
    const { dialog, field } = await openMandateEditor();
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    server.refuseResolve = true;
    fireEvent.click(within(card).getByRole("button", { name: "Accept" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "You can't do this: Resolution refused",
    );
    expect(within(dialog).getByRole("group", { name: "Proposed mandate" })).toBeInTheDocument();
    expect(field).toHaveValue("Ship weekly.");
    expect(server.mandate).toBe("Ship weekly.");
  });

  it("keeps a failed Dismiss's error even when the proposal is already gone", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Ship daily.");
    renderHeader();
    const { dialog } = await openMandateEditor();
    const card = await within(dialog).findByRole("group", { name: "Proposed mandate" });
    // Someone else resolved it meanwhile, so the Dismiss misses and the list comes back empty.
    server.proposals = [];
    fireEvent.click(within(card).getByRole("button", { name: "Dismiss" }));
    await waitFor(() =>
      expect(within(dialog).queryByRole("region", { name: "Proposed changes" })).toBeNull(),
    );
    expect(within(dialog).getByRole("alert")).toHaveTextContent("Not found");
  });

  it("doesn't retry a refused proposals list", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    server.refuseListReads = true;
    // The default retry count with no delay, so a retried refusal would show at once.
    const client = renderHeader({ queries: { retryDelay: 0 } });
    const listReads = () =>
      server.recorded.filter(
        (request) =>
          request.method === "GET" && request.path === `${PROJECT}/factory/mandate-proposals`,
      ).length;
    // The menu's count reads first and stops at the refusal.
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.mandateProposals(PROJECT_ID))).toMatchObject({
        status: "error",
        fetchStatus: "idle",
      }),
    );
    const before = listReads();
    const { dialog } = await openMandateEditor();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("load proposed changes");
    expect(listReads()).toBe(before + 1);
  });

  it("retries a failed proposals list", async () => {
    const server = serve({ mandate: "Ship weekly.", level: LEVEL_MANAGE, betaAvailable: true });
    await propose("Ship daily.");
    // The default retry count with no delay: a passing failure is retried before it shows.
    renderHeader({ queries: { retryDelay: 0 } });
    // The menu's count has read the list; the dialog's own read and its 3 retries fail.
    await screen.findByRole("button", { name: "Project actions for Payments, 1 proposal waiting" });
    server.failListReads = 4;
    const { dialog } = await openMandateEditor();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("load proposed changes");
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(
      await within(dialog).findByRole("group", { name: "Proposed mandate" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });
});
