import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import type * as ConversationsModule from "@/hooks/useConversations";
import { ProjectHomeTitle } from "./ProjectHomeHeader";

// The project's header menu is rendered alone, with the real Factory gate and a fake server.
const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const actions = vi.hoisted(() => ({
  openRename: () => undefined,
  openSettings: () => undefined,
  openDelete: () => undefined,
  onMenuOpen: () => undefined,
  onMenuClose: () => undefined,
  onCloseAutoFocus: () => undefined,
}));

vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => false }));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useProjects: () => ({
    data: [{ id: PROJECT_ID, name: "Payments" }],
    isPending: false,
    isSuccess: true,
  }),
  useProjectConfig: () => ({ data: {} }),
}));
vi.mock("@/components/ProjectIconPicker", () => ({ ProjectLandingIcon: () => null }));
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: () => ({ actions, dialogs: null }) }));

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

type Stage = Record<string, unknown>;

/** Serves the project's *stages* at *level*, and *counts* of tickets by stage. */
function serve({
  stages,
  level = LEVEL_EDIT,
  counts = {},
  summaryFails = false,
  settingsFailures = 0,
}: {
  stages: Stage[];
  level?: number;
  counts?: Record<string, number>;
  summaryFails?: boolean;
  /** How many reads of the settings fail before they succeed. */
  settingsFailures?: number;
}): Recorded[] {
  let failures = settingsFailures;
  const recorded: Recorded[] = [];
  const project = `/v1/projects/${PROJECT_ID}`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      recorded.push({ method, path: url.pathname, body });
      let reply: [number, unknown] = [404, { error: { code: "not_found", message: "Not found" } }];
      if (url.pathname === `${project}/factory` && failures > 0) {
        failures -= 1;
        reply = [500, { error: { message: "Unavailable" } }];
      } else if (url.pathname === `${project}/factory`) {
        reply = [200, { stages: { stages }, permission_level: level }];
      } else if (url.pathname === `${project}/tickets/summary`) {
        const summary = stages.map((stage) => ({
          id: stage.id,
          count: counts[String(stage.id)] ?? 0,
          more: false,
        }));
        reply = summaryFails
          ? [500, { error: { message: "Unavailable" } }]
          : [200, { stages: summary }];
      } else if (url.pathname === `${project}/factory/stages` && method === "PUT") {
        reply = [200, { stages: (body as { stages: unknown[] }).stages }];
      }
      return new Response(JSON.stringify(reply[1]), {
        status: reply[0],
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return recorded;
}

function renderHeader({ factory = true, cached }: { factory?: boolean; cached?: Stage[] } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (cached) {
    client.setQueryData(factoryKeys.settings(PROJECT_ID), {
      stages: { stages: cached },
      permission_level: LEVEL_EDIT,
    });
  }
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
}

function openMenu() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
    button: 0,
  });
}

async function openEditor() {
  openMenu();
  fireEvent.click(await screen.findByRole("menuitem", { name: "Edit stages" }));
  return screen.findByRole("dialog", { name: "Edit stages" });
}

function saved(recorded: Recorded[]): { stages: Stage[]; moves: unknown } {
  const save = recorded.find((request) => request.method === "PUT");
  if (!save) throw new Error("The stages weren't saved");
  return save.body as { stages: Stage[]; moves: unknown };
}

const END_STAGES: Stage[] = [
  { id: "open", name: "Open", instructions: "", is_complete: false, outcome: null },
  { id: "review", name: "Review", instructions: "Check it", is_complete: false, outcome: null },
  { id: "merged", name: "Merged", instructions: "", is_complete: true, outcome: "done" },
  { id: "dropped", name: "Dropped", instructions: "", is_complete: true, outcome: "cancelled" },
];

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Factory stage editor", () => {
  it("is offered only to Editors of a Factory project", async () => {
    const recorded = serve({ stages: END_STAGES, level: LEVEL_READ });
    renderHeader();
    await waitFor(() =>
      expect(recorded.map((request) => request.path)).toContain(
        `/v1/projects/${PROJECT_ID}/factory`,
      ),
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Rename project" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Edit stages" })).toBeNull();
    cleanup();

    const off = serve({ stages: END_STAGES });
    renderHeader({ factory: false });
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Rename project" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Edit stages" })).toBeNull();
    expect(off.filter((request) => request.path.includes("/factory"))).toEqual([]);
  });

  it("edits the server's current stages, not a cached copy", async () => {
    serve({ stages: END_STAGES });
    renderHeader({ cached: [{ id: "old", name: "Stale" }] });
    const dialog = await openEditor();
    expect(await within(dialog).findByRole("textbox", { name: "Stage name 3" })).toHaveValue(
      "Merged",
    );
    expect(within(dialog).queryByDisplayValue("Stale")).toBeNull();
  });

  it("shows a failed read instead of editing the cached stages", async () => {
    serve({ stages: END_STAGES, settingsFailures: 1 });
    renderHeader({ cached: [{ id: "old", name: "Stale" }] });
    const dialog = await openEditor();
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Couldn’t load the stages.");
    expect(within(dialog).queryByDisplayValue("Stale")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findByRole("textbox", { name: "Stage name 3" })).toHaveValue(
      "Merged",
    );
  });

  it("edits end stages and outcomes, and sends both fields for every stage", async () => {
    const recorded = serve({ stages: END_STAGES });
    renderHeader();
    const dialog = await openEditor();
    const ends = await within(dialog).findByRole("region", { name: "End stages" });
    const active = within(dialog).getByRole("region", { name: "Stages" });
    const dropped = within(ends).getByRole("radiogroup", { name: "Outcome of Dropped" });
    expect(within(dropped).getByRole("radio", { name: "Cancelled" })).toBeChecked();

    fireEvent.click(within(ends).getByRole("button", { name: "Add end stage" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Stage name 5" }), {
      target: { value: "Shipped" },
    });
    // A project keeps one end stage: removing two leaves the last one unremovable.
    fireEvent.click(within(ends).getByRole("button", { name: "Remove Dropped" }));
    fireEvent.click(within(ends).getByRole("button", { name: "Remove Merged" }));
    expect(within(ends).getByRole("button", { name: "Remove Shipped" })).toBeDisabled();
    expect(within(ends).queryByRole("button", { name: "Move Shipped to stages" })).toBeNull();
    // Undo puts a stage back where it was.
    fireEvent.click(within(dialog).getByRole("button", { name: "Undo removal of Merged" }));
    fireEvent.click(
      within(within(ends).getByRole("radiogroup", { name: "Outcome of Merged" })).getByRole(
        "radio",
        { name: "Cancelled" },
      ),
    );
    // Review becomes an end stage, after which Open is the only active stage.
    fireEvent.click(within(active).getByRole("button", { name: "Move Review to end stages" }));
    expect(within(active).queryByRole("button", { name: "Move Open to end stages" })).toBeNull();
    fireEvent.click(within(ends).getByRole("button", { name: "Move Merged to stages" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const { stages, moves } = saved(recorded);
    expect(stages.map((stage) => [stage.name, stage.is_complete, stage.outcome])).toEqual([
      ["Open", false, null],
      ["Merged", false, null],
      ["Review", true, "done"],
      ["Shipped", true, "done"],
    ]);
    expect(stages.find((stage) => stage.id === "review")?.instructions).toBe("Check it");
    expect(moves).toEqual({});
  });

  it("refuses to save without an active stage or before it knows where tickets are", async () => {
    serve({ stages: END_STAGES, summaryFails: true });
    renderHeader();
    const dialog = await openEditor();
    const active = await within(dialog).findByRole("region", { name: "Stages" });
    const save = within(dialog).getByRole("button", { name: "Save stages" });
    fireEvent.click(within(active).getByRole("button", { name: "Remove Review" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Couldn’t check which stages hold tickets.",
    );
    expect(save).toBeDisabled();
    fireEvent.click(within(active).getByRole("button", { name: "Remove Open" }));
    expect(dialog).toHaveTextContent(
      "Keep at least one stage before the end stages: tickets start in the first.",
    );
    expect(save).toBeDisabled();
  });

  it("keeps one list against an older server and asks where removed tickets go", async () => {
    const recorded = serve({
      stages: [
        { id: "open", name: "Open", is_complete: false },
        { id: "review", name: "Review", is_complete: false },
        { id: "done", name: "Done", is_complete: true },
      ],
      counts: { review: 2 },
    });
    renderHeader();
    const dialog = await openEditor();
    const list = await within(dialog).findByRole("region", { name: "Stages" });
    expect(within(dialog).queryByRole("region", { name: "End stages" })).toBeNull();
    expect(within(dialog).queryByRole("radiogroup")).toBeNull();
    // A new stage goes before the last one, which keeps finishing tickets.
    fireEvent.click(within(list).getByRole("button", { name: "Add stage" }));
    fireEvent.change(within(dialog).getByRole("textbox", { name: "Stage name 3" }), {
      target: { value: "QA" },
    });
    fireEvent.click(within(list).getByRole("button", { name: "Remove Review" }));
    const save = within(dialog).getByRole("button", { name: "Save stages" });
    await waitFor(() => expect(save).toBeDisabled());
    fireEvent.keyDown(
      within(dialog).getByRole("combobox", { name: "Move tickets from Review to" }),
      { key: "ArrowDown" },
    );
    fireEvent.click(await screen.findByRole("option", { name: "Open" }));
    expect(save).toBeEnabled();
    fireEvent.click(save);

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const { stages, moves } = saved(recorded);
    // An older server refuses outcome and ends tickets in the last stage.
    expect(stages.map((stage) => Object.keys(stage).sort())).toEqual([
      ["id", "instructions", "name"],
      ["id", "instructions", "name"],
      ["id", "instructions", "name"],
    ]);
    expect(stages.map((stage) => stage.name)).toEqual(["Open", "QA", "Done"]);
    expect(moves).toEqual({ review: "open" });
  });
});
