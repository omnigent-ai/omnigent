import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, type FactorySettings } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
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

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

type Stage = Record<string, unknown>;

/** Serves the project's *stages* at *level*, and *counts* of tickets by stage. */
function serve({
  stages,
  creatorControls,
  level = LEVEL_EDIT,
  counts = {},
  summaryFails = false,
  settingsFailures = 0,
  settingsFailAfterSave = false,
  reviewStage,
  reviewStageFailures = 0,
}: {
  stages: Stage[];
  creatorControls?: boolean;
  level?: number;
  counts?: Record<string, number>;
  summaryFails?: boolean;
  reviewStage?: string;
  /** How many review-stage writes fail before one succeeds. */
  reviewStageFailures?: number;
  /** How many reads of the settings fail before they succeed. */
  settingsFailures?: number;
  /** Refuse settings reads after the stages write has succeeded. */
  settingsFailAfterSave?: boolean;
}): Recorded[] {
  let failures = settingsFailures;
  let reviewFailuresLeft = reviewStageFailures;
  const recorded: Recorded[] = [];
  let didSave = false;
  const project = `/v1/projects/${PROJECT_ID}`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      recorded.push({ method, path: url.pathname, body });
      let reply: [number, unknown] = [404, { error: { code: "not_found", message: "Not found" } }];
      if (url.pathname === "/v1/factory/shared-projects") {
        const shared = [
          { id: PROJECT_ID, name: "Payments", config: {}, shared: true, permission_level: level },
        ];
        reply = [200, { object: "list", data: ownership.owned ? [] : shared, next_cursor: null }];
      } else if (
        url.pathname === `${project}/factory` &&
        (failures > 0 || (didSave && settingsFailAfterSave))
      ) {
        failures -= 1;
        reply = [500, { error: { message: "Unavailable" } }];
      } else if (url.pathname === `${project}/factory`) {
        reply = [
          200,
          {
            stages: { stages },
            stage_settings_fingerprint: "settings-before",
            review_stage: reviewStage,
            creator_controls: creatorControls,
            permission_level: level,
          },
        ];
      } else if (url.pathname === `${project}/tickets/summary`) {
        const summary = stages.map((stage) => ({
          id: stage.id,
          count: counts[String(stage.id)] ?? 0,
          more: false,
        }));
        reply = summaryFails
          ? [500, { error: { message: "Unavailable" } }]
          : [200, { stages: summary }];
      } else if (url.pathname === `${project}/factory/settings` && method === "PATCH") {
        reply =
          reviewFailuresLeft-- > 0
            ? [500, { error: { message: "Settings unavailable" } }]
            : [200, { stages: { stages }, ...(body as object), permission_level: level }];
      } else if (url.pathname === `${project}/factory/stages` && method === "PUT") {
        didSave = true;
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
  return client;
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
  ownership.owned = true;
});

describe("Factory stage editor", () => {
  it("sends no review-stage write when it didn't change", async () => {
    const recorded = serve({ stages: END_STAGES, reviewStage: "review" });
    renderHeader();
    const dialog = await openEditor();
    expect(await within(dialog).findByRole("combobox", { name: "Review stage" })).toHaveTextContent(
      "Review",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    expect(recorded.filter((request) => request.method !== "GET").map((r) => r.method)).toEqual([
      "PUT",
    ]);
  });

  it("says when the stages saved but the review stage didn't, and edits on from the saved stages", async () => {
    const recorded = serve({
      stages: END_STAGES,
      reviewStage: "review",
      reviewStageFailures: 1,
      counts: { dropped: 1 },
    });
    renderHeader();
    let dialog = await openEditor();
    const ends = await within(dialog).findByRole("region", { name: "End stages" });
    fireEvent.click(within(ends).getByRole("button", { name: "Remove Dropped" }));
    fireEvent.keyDown(
      await within(dialog).findByRole("combobox", { name: "Move tickets from Dropped to" }),
      { key: "ArrowDown" },
    );
    fireEvent.click(await screen.findByRole("option", { name: "Merged" }));
    fireEvent.click(within(dialog).getByRole("combobox", { name: "Review stage" }));
    fireEvent.click(await screen.findByRole("option", { name: "Merged" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    dialog = screen.getByRole("dialog", { name: "Edit stages" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Stages saved; couldn’t set the review stage",
    );
    // The reloaded editor keeps the choice the failed save didn't set.
    expect(await within(dialog).findByRole("combobox", { name: "Review stage" })).toHaveTextContent(
      "Merged",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    const writes = recorded.filter((request) => request.method !== "GET");
    expect(writes.map((request) => request.method)).toEqual(["PUT", "PATCH", "PUT", "PATCH"]);
    // The failed write still refreshes the settings before the retry.
    const between = recorded.slice(recorded.indexOf(writes[1]), recorded.indexOf(writes[2]));
    expect(between).toContainEqual({
      method: "GET",
      path: `/v1/projects/${PROJECT_ID}/factory`,
      body: undefined,
    });
    expect((writes[0].body as { moves: unknown }).moves).toEqual({ dropped: "merged" });
    // The retry sends the stages as saved, without repeating the move the first save made.
    const retry = writes[2].body as { stages: Stage[]; moves: unknown };
    expect(retry.stages.map((stage) => stage.id)).toEqual(["open", "review", "merged"]);
    expect(retry.moves).toEqual({});
    expect(writes[3].body).toEqual({ review_stage: "merged" });
  });

  it.each([true, false])(
    "uses creator controls for a Manager's review stage (%s)",
    async (creatorControls) => {
      ownership.owned = false;
      const recorded = serve({
        stages: END_STAGES,
        reviewStage: "review",
        creatorControls,
        level: LEVEL_MANAGE,
      });
      renderHeader();
      await screen.findByRole("button", { name: "Project actions for Payments" });
      expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
      const dialog = await openEditor();
      await within(dialog).findByRole("textbox", { name: "Stage name 1" });
      if (!creatorControls) {
        expect(within(dialog).queryByRole("combobox", { name: "Review stage" })).toBeNull();
        return;
      }
      fireEvent.click(within(dialog).getByRole("combobox", { name: "Review stage" }));
      fireEvent.click(await screen.findByRole("option", { name: "Merged" }));
      fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
      expect(recorded).toContainEqual({
        method: "PATCH",
        path: `/v1/projects/${PROJECT_ID}/factory/settings`,
        body: { review_stage: "merged" },
      });
    },
  );

  it("lets the owner pick a stage's color and icon, and any stage as the review stage", async () => {
    const recorded = serve({ stages: END_STAGES, reviewStage: "review" });
    renderHeader();
    const dialog = await openEditor();
    fireEvent.click(await within(dialog).findByRole("button", { name: "Color and icon for Open" }));
    const picker = await screen.findByRole("dialog", { name: "Color and icon for Open" });
    fireEvent.click(within(picker).getByRole("radio", { name: "Green" }));
    fireEvent.click(within(picker).getByRole("radio", { name: "Rocket" }));
    expect(within(picker).getByRole("radio", { name: "Green" })).toBeChecked();
    fireEvent.keyDown(picker, { key: "Escape" });
    expect(screen.getByRole("dialog", { name: "Edit stages" })).toBeInTheDocument();
    const review = await within(dialog).findByRole("combobox", { name: "Review stage" });
    expect(review).toHaveTextContent("Review");
    // End stages are offered too: the server accepts any stage.
    fireEvent.click(review);
    fireEvent.click(await screen.findByRole("option", { name: "Merged" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));

    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    expect(saved(recorded).stages[0]).toMatchObject({ id: "open", color: "green", icon: "rocket" });
    const writes = recorded.filter((request) => request.method !== "GET");
    expect(writes.map((request) => request.method)).toEqual(["PUT", "PATCH"]);
    expect(writes[1]).toEqual({
      method: "PATCH",
      path: `/v1/projects/${PROJECT_ID}/factory/settings`,
      body: { review_stage: "merged" },
    });
    // The settings are read again after the review stage is set, not only after the stages.
    const patchAt = recorded.indexOf(writes[1]);
    await waitFor(() =>
      expect(
        recorded
          .slice(patchAt)
          .some(
            (request) =>
              request.method === "GET" && request.path === `/v1/projects/${PROJECT_ID}/factory`,
          ),
      ).toBe(true),
    );
  });

  it("saves a stage's reset color and icon as the defaults, without its old choices", async () => {
    const stages = END_STAGES.map((stage) =>
      stage.id === "review" ? { ...stage, color: "purple", icon: "wrench" } : stage,
    );
    const recorded = serve({ stages, reviewStage: "review" });
    renderHeader();
    const dialog = await openEditor();
    fireEvent.click(
      await within(dialog).findByRole("button", { name: "Color and icon for Review" }),
    );
    const picker = await screen.findByRole("dialog", { name: "Color and icon for Review" });
    expect(within(picker).getByRole("radio", { name: "Purple" })).toBeChecked();
    fireEvent.click(within(picker).getByRole("button", { name: "Reset color and icon" }));
    expect(within(picker).getByRole("button", { name: "Reset color and icon" })).toBeDisabled();
    fireEvent.keyDown(picker, { key: "Escape" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    const review = saved(recorded).stages[1];
    expect(review).toMatchObject({ id: "review", name: "Review" });
    expect(review).not.toHaveProperty("color");
    expect(review).not.toHaveProperty("icon");
  });

  it("shows the stage the server falls back to when the review stage is removed", async () => {
    const recorded = serve({ stages: END_STAGES, reviewStage: "merged" });
    renderHeader();
    const dialog = await openEditor();
    const review = await within(dialog).findByRole("combobox", { name: "Review stage" });
    expect(review).toHaveTextContent("Merged");
    const ends = within(dialog).getByRole("region", { name: "End stages" });
    fireEvent.click(within(ends).getByRole("button", { name: "Remove Merged" }));
    // Without the chosen stage the server uses Review, and with neither, no stage.
    expect(review).toHaveTextContent("Review");
    const active = within(dialog).getByRole("region", { name: "Stages" });
    fireEvent.click(within(active).getByRole("button", { name: "Remove Review" }));
    expect(review).toHaveTextContent("No review stage");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    expect(recorded.filter((request) => request.method !== "GET").map((r) => r.method)).toEqual([
      "PUT",
    ]);
  });

  it("keeps showing the saved review stage when a newly picked one is removed", async () => {
    const recorded = serve({ stages: END_STAGES, reviewStage: "merged" });
    renderHeader();
    const dialog = await openEditor();
    const review = await within(dialog).findByRole("combobox", { name: "Review stage" });
    fireEvent.click(review);
    fireEvent.click(await screen.findByRole("option", { name: "Dropped" }));
    expect(review).toHaveTextContent("Dropped");
    const ends = within(dialog).getByRole("region", { name: "End stages" });
    fireEvent.click(within(ends).getByRole("button", { name: "Remove Dropped" }));
    // Nothing replaces the saved choice, so Merged stays the review stage.
    expect(review).toHaveTextContent("Merged");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    expect(recorded.filter((request) => request.method !== "GET").map((r) => r.method)).toEqual([
      "PUT",
    ]);
  });

  it("lets a shared Editor set a stage's color and icon, without the owner's review stage", async () => {
    ownership.owned = false;
    const recorded = serve({ stages: END_STAGES, reviewStage: "review" });
    renderHeader();
    // A shared project's menu appears once the server says who may edit it.
    await screen.findByRole("button", { name: "Project actions for Payments" });
    const dialog = await openEditor();
    fireEvent.click(await within(dialog).findByRole("button", { name: "Color and icon for Open" }));
    const picker = await screen.findByRole("dialog", { name: "Color and icon for Open" });
    fireEvent.click(within(picker).getByRole("radio", { name: "Green" }));
    fireEvent.keyDown(picker, { key: "Escape" });
    expect(within(dialog).queryByRole("combobox", { name: "Review stage" })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Save stages" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit stages" })).toBeNull());
    expect(saved(recorded).stages[0]).toMatchObject({ id: "open", color: "green" });
    expect(recorded.filter((request) => request.method !== "GET").map((r) => r.method)).toEqual([
      "PUT",
    ]);
  });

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
    const recorded = serve({ stages: END_STAGES, settingsFailAfterSave: true });
    const client = renderHeader();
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
    // Saving stages must invalidate the old completion identity even if the settings read fails.
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.settings(PROJECT_ID))?.status).toBe("error"),
    );
    expect(client.getQueryData(factoryKeys.settings(PROJECT_ID))).toMatchObject({
      stages: { stages: saved(recorded).stages },
    });
    expect(
      client.getQueryData<FactorySettings>(factoryKeys.settings(PROJECT_ID))
        ?.stage_settings_fingerprint,
    ).toBeUndefined();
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
