// Tests for ScheduledTaskRow: the server-sourced next-run text and the ⋯ menu
// actions (Run now / Pause-Resume / Edit / Share / Clone / Delete) dispatching their callbacks.
//
// The row is fully props-driven, so these render it directly with a built task
// object — no hook mocking needed. The ⋯ menu is a Radix dropdown; opening it
// uses pointerDown on the trigger (matching the TasksPage tests).

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { factoryKeys } from "@/lib/factoryApi";
import factorySlackManager from "./__fixtures__/factorySlackManager.json";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { ScheduledTaskRow } from "./ScheduledTaskRow";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as RoutingModule from "@/lib/routing";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";

// Capture navigate() calls; the row uses `@/lib/routing`'s useNavigate, which
// falls back to react-router-dom. Mocking it lets us assert the target without
// a full router history.
const navigate = vi.fn();
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => navigate };
});

function task(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: "st_1",
    name: "Nightly triage",
    prompt: "Triage",
    rrule: "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=0",
    ownerUserId: null,
    agentId: "ag_1",
    timezone: "UTC",
    createdAt: 1,
    updatedAt: 2,
    modelOverride: null,
    reasoningEffort: null,
    permissionMode: null,
    mcpServices: [],
    sessionMode: "new",
    sessionId: null,
    workspace: null,
    hostId: null,
    executionTarget: "connected_host",
    projectId: null,
    state: "active",
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    nextRunAt: null,
    ...overrides,
  };
}

// A fixed `now` so the relative next-run label is deterministic (the real hook
// supplies a ticking clock; the row just formats the delta against whatever it's
// given).
const NOW = new Date("2026-03-10T12:00:00Z");

function renderRow(
  t: ScheduledTask,
  handlers: Partial<Parameters<typeof ScheduledTaskRow>[0]> = {},
  {
    detailPage = false,
    factory = false,
    watcherBindingCached = true,
  }: { detailPage?: boolean; factory?: boolean; watcherBindingCached?: boolean } = {},
) {
  const props = {
    task: t,
    now: NOW,
    onEdit: vi.fn(),
    onPauseToggle: vi.fn(),
    onRunNow: vi.fn(),
    onDelete: vi.fn(),
    busy: false,
    ...handlers,
  };
  const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  if (watcherBindingCached)
    queryClient.setQueryData(
      [...factoryKeys.slackLinks("1".repeat(32)), "watchers"],
      [{ id: "2".repeat(32), manager_task_id: t.id, desired_state: "active" }],
    );
  render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { automations_v2: detailPage, factory },
        }}
      >
        <MemoryRouter>
          <TooltipProvider>
            <ScheduledTaskRow {...props} />
          </TooltipProvider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return props;
}

afterEach(() => {
  cleanup();
  navigate.mockReset();
});

describe("next-run text (server-sourced, relative delta)", () => {
  it("renders the relative next-run with a 'Next run' prefix when nextRunAt is set", () => {
    // A near-future instant (2h1m past the fixed NOW) → a relative "in 2 hours"
    // label. Relative formatting is covered in scheduleText.test.ts; here we
    // assert the row surfaces it with the prefix, using the injected `now`.
    const future = new Date(NOW.getTime() + 2 * 60 * 60 * 1000 + 60_000).toISOString();
    renderRow(task({ nextRunAt: future }));
    const nextRun = screen.getByTestId("task-next-run");
    expect(nextRun.textContent).toBe("Next run in 2 hours");
  });

  it("renders NO next-run text when nextRunAt is null (paused / unarmed)", () => {
    renderRow(task({ nextRunAt: null }));
    expect(screen.queryByTestId("task-next-run")).toBeNull();
  });

  it("names the events of an event trigger in place of its server-kept schedule", () => {
    const future = new Date(NOW.getTime() + 60 * 60 * 1000).toISOString();
    renderRow(
      task({
        rrule: "FREQ=WEEKLY",
        nextRunAt: future,
        triggerConfig: { provider: "omnigent", events: ["turn.completed"] },
      }),
    );
    expect(screen.getByTestId("task-schedule-line")).toHaveTextContent("Runs on Turn completed");
    expect(screen.queryByTestId("task-next-run")).toBeNull();
  });
});

describe("⋯ menu actions", () => {
  it("dispatches onRunNow when 'Run now' is selected", () => {
    const onRunNow = vi.fn();
    const t = task();
    renderRow(t, { onRunNow });
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    fireEvent.click(screen.getByTestId("task-run-now"));
    expect(onRunNow).toHaveBeenCalledWith(t);
  });

  it("offers Run now even for a paused task (manual override)", () => {
    const onRunNow = vi.fn();
    const t = task({ state: "paused" });
    renderRow(t, { onRunNow });
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    const runNow = screen.getByTestId("task-run-now");
    expect(runNow).toBeInTheDocument();
    fireEvent.click(runNow);
    expect(onRunNow).toHaveBeenCalledWith(t);
  });

  it("offers Share only when the page passes onShare, and dispatches it", () => {
    const onShare = vi.fn();
    const t = task();
    renderRow(t, { onShare });
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    expect(onShare).toHaveBeenCalledWith(t);

    cleanup();
    renderRow(t);
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    expect(screen.getByTestId("task-edit")).toBeInTheDocument();
    expect(screen.queryByTestId("task-share")).toBeNull();
  });

  // The page passes the reason, e.g. for a legacy automation.
  it.each([
    ["⋯ menu", () => fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 })],
    ["right-click menu", () => fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"))],
  ])("shows Share disabled with its reason in the %s, without dispatching", async (_, open) => {
    const onShare = vi.fn();
    const reason = "This is a legacy automation. Recreate it to share it.";
    renderRow(task(), { onShare, shareDisabledReason: reason });
    open();
    const share = screen.getByRole("menuitem", { name: "Share" });
    expect(share).toHaveAttribute("aria-disabled", "true");
    fireEvent.focus(share);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
    fireEvent.click(share);
    expect(onShare).not.toHaveBeenCalled();
  });

  it.each([
    ["⋯ menu", () => fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 })],
    ["right-click menu", () => fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"))],
  ])("offers Clone in the %s only when the page passes onClone", (_label, open) => {
    const onClone = vi.fn();
    const t = task();
    renderRow(t, { onClone });
    open();
    fireEvent.click(screen.getByRole("menuitem", { name: "Clone" }));
    expect(onClone).toHaveBeenCalledWith(t);

    cleanup();
    renderRow(t);
    open();
    expect(screen.getByTestId("task-edit")).toBeInTheDocument();
    expect(screen.queryByTestId("task-clone")).toBeNull();
  });

  it.each([
    ["⋯ menu", () => fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 })],
    ["right-click menu", () => fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"))],
  ])("leaves Delete out of the %s when the page passes no onDelete", (_label, open) => {
    renderRow(task(), { onDelete: undefined });
    open();
    expect(screen.getByTestId("task-run-now")).toBeInTheDocument();
    expect(screen.getByTestId("task-edit")).toBeInTheDocument();
    expect(screen.getByTestId("task-pause-toggle")).toBeInTheDocument();
    expect(screen.queryByTestId("task-delete")).toBeNull();
  });

  it("offers neither menu when the page hides the row's actions", () => {
    renderRow(task(), { hideActions: true });
    expect(screen.queryByTestId("task-row-menu")).toBeNull();
    fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("disables the menu trigger while the row is busy", () => {
    renderRow(task(), { busy: true });
    expect(screen.getByTestId("task-row-menu")).toBeDisabled();
  });
});

describe("an automation shared with the viewer", () => {
  const shared = (overrides: Partial<ScheduledTask> = {}) =>
    task({
      ownerUserId: "alice@example.com",
      viewerRole: "viewer",
      ownerDisplayName: "Alice",
      ...overrides,
    });
  const ACTIONS = [
    "task-run-now",
    "task-edit",
    "task-share",
    "task-clone",
    "task-pause-toggle",
    "task-delete",
  ];

  it("names the owner before the schedule", () => {
    renderRow(shared({ ownerDisplayName: null }));
    expect(screen.getByTestId("task-schedule-line").textContent).toMatch(
      /^Shared by alice@example\.com · Weekdays/,
    );
    cleanup();
    renderRow(task({ ownerUserId: "alice@example.com" }));
    expect(screen.queryByTestId("task-owner")).toBeNull();
  });

  it.each([
    ["⋯ menu", () => fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 })],
    ["right-click menu", () => fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"))],
  ])("shows every action disabled in the %s, saying only the owner can", async (_l, open) => {
    const handlers = {
      onEdit: vi.fn(),
      onPauseToggle: vi.fn(),
      onRunNow: vi.fn(),
      onDelete: vi.fn(),
      onShare: vi.fn(),
      onClone: vi.fn(),
    };
    renderRow(shared({ state: "paused" }), handlers);
    open();
    for (const testId of ACTIONS) {
      const item = screen.getByTestId(testId);
      expect(item).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(item);
    }
    expect(screen.getByTestId("task-pause-toggle")).toHaveTextContent("Resume");
    for (const handler of Object.values(handlers)) expect(handler).not.toHaveBeenCalled();
    fireEvent.focus(screen.getByTestId("task-delete").parentElement!);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Only the automation's owner can delete it.",
    );
  });
});

describe("card-body navigation", () => {
  it("navigates to the task's detail page when the card body is clicked", () => {
    const t = task({ id: "st_42" });
    renderRow(t, {}, { detailPage: true });
    fireEvent.click(screen.getByTestId("task-row-open"));
    expect(navigate).toHaveBeenCalledWith("/tasks/st_42");
  });

  it("keeps the card body inert while the detail page is behind its release flag", () => {
    renderRow(task({ id: "st_42" }));
    expect(screen.queryByTestId("task-row-open")).toBeNull();
    fireEvent.click(screen.getByText("Nightly triage"));
    expect(navigate).not.toHaveBeenCalled();
  });

  it("opening the ⋯ menu does NOT navigate", () => {
    renderRow(task({ id: "st_42" }), {}, { detailPage: true });
    // Radix opens on pointerdown; the trigger stops propagation so the
    // card-body navigation never fires.
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    expect(screen.getByTestId("task-run-now")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("selecting a menu item dispatches its callback without navigating", () => {
    const onRunNow = vi.fn();
    const t = task({ id: "st_42" });
    renderRow(t, { onRunNow }, { detailPage: true });
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    fireEvent.click(screen.getByTestId("task-run-now"));
    expect(onRunNow).toHaveBeenCalledWith(t);
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("last-run failure warning", () => {
  it.each(["active", "paused"] as const)("shows a red warning on a %s automation", (state) => {
    renderRow(task({ state, lastRunStatus: "failed" }), {}, { detailPage: true });
    const warning = screen.getByRole("img", { name: "Last run failed" });
    expect(warning).toHaveClass("text-status-red");
    expect(warning).toHaveAttribute("title", "Last run failed");
    expect(screen.getByTestId("task-row-open")).toHaveAccessibleDescription("Last run failed");
    expect(screen.getByTestId("task-row-open")).toHaveAttribute("aria-describedby", warning.id);
    fireEvent.click(warning);
    expect(navigate).toHaveBeenCalledWith("/tasks/st_1");
  });

  it.each([null, "succeeded", "running", "skipped"] as const)(
    "does not warn for %s",
    (lastRunStatus) => {
      renderRow(task({ lastRunStatus }));
      expect(screen.queryByRole("img", { name: "Last run failed" })).toBeNull();
    },
  );

  it("also warns when the detail page is disabled", () => {
    renderRow(task({ state: "paused", lastRunStatus: "failed" }));
    expect(screen.getByRole("img", { name: "Last run failed" })).toBeInTheDocument();
  });
});

it.each(["continue", "new"] as const)(
  "uses trigger controls only for continued templates: %s",
  async (sessionMode) => {
    renderRow(
      task({
        prompt: "This automation watches Slack and starts one Omnigent session",
        rrule: "FREQ=MINUTELY;INTERVAL=10",
        sessionMode,
        nextRunAt: "2026-03-10T14:00:00Z",
      }),
    );
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    expect(await screen.findByTestId("task-edit")).toBeInTheDocument();
    const scheduleLine = screen.getByTestId("task-schedule-line");
    if (sessionMode === "continue") {
      expect(scheduleLine).toHaveTextContent("Runs when new items match");
      expect(scheduleLine).not.toHaveTextContent("Every 10 minutes");
      expect(screen.queryByTestId("task-next-run")).not.toBeInTheDocument();
      expect(screen.queryByTestId("task-run-now")).not.toBeInTheDocument();
    } else {
      expect(scheduleLine).toHaveTextContent("Every 10 minutes");
      expect(screen.getByTestId("task-next-run")).toBeInTheDocument();
      expect(screen.getByTestId("task-run-now")).toBeInTheDocument();
    }
  },
);

describe("right-click context menu", () => {
  it("opens the same actions on right-click and dispatches the selection", () => {
    const onDelete = vi.fn();
    const t = task();
    renderRow(t, { onDelete });
    fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
    expect(screen.getByTestId("task-run-now")).toBeInTheDocument();
    expect(screen.getByTestId("task-edit")).toBeInTheDocument();
    expect(screen.getByTestId("task-pause-toggle").textContent).toBe("Pause");
    fireEvent.click(screen.getByTestId("task-delete"));
    expect(onDelete).toHaveBeenCalledWith(t);
  });

  it("opens on the clickable card body without navigating", () => {
    renderRow(task({ id: "st_42" }), {}, { detailPage: true });
    fireEvent.contextMenu(screen.getByTestId("task-row-open"));
    expect(screen.getByTestId("task-edit")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("does not open while the row is busy", () => {
    renderRow(task(), { busy: true });
    fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
    expect(screen.queryByTestId("task-run-now")).toBeNull();
  });
});

describe("Factory watcher restrictions", () => {
  it("closes connection guidance with one Escape and restores the menu item", async () => {
    const user = userEvent.setup({ skipHover: true });
    renderRow(
      task({
        prompt: factorySlackManager.prompt,
        viewerRole: "owner",
        managedBy: {
          kind: "slack_binding",
          project_id: "1".repeat(32),
          connection_id: "2".repeat(32),
          provider: "slack",
          watcher: "current",
          slack_channel_id: "C0FACTORY",
          run_blocked_reason: null,
        },
      }),
      {},
      { factory: true },
    );
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    const item = screen.getByTestId("task-edit");
    act(() => item.focus());
    const guidance = await screen.findByRole("dialog", { name: "Automation connection" });
    await user.tab();
    expect(within(guidance).getByRole("link", { name: "Manage in Connections" })).toHaveFocus();
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: "Automation connection" })).toBeNull();
      expect(item).toHaveFocus();
    });
    act(() => item.blur());
    act(() => item.focus());
    expect(await screen.findByRole("dialog", { name: "Automation connection" })).toBeVisible();
  });

  it.each(
    (["dropdown", "context"] as const).flatMap((menu) =>
      (
        [
          ["task-edit", "onEdit"],
          ["task-delete", "onDelete"],
          ["task-pause-toggle", "onPauseToggle"],
        ] as const
      ).map(([control, handler]) => ({ menu, control, handler })),
    ),
  )(
    "keeps focus on $control in the $menu menu when the binding resolves as unbound",
    async ({ menu, control, handler }) => {
      const user = userEvent.setup();
      let resolveBinding!: (response: Response) => void;
      const bindingResponse = new Promise<Response>((resolve) => {
        resolveBinding = resolve;
      });
      const fetchBinding = vi.spyOn(globalThis, "fetch").mockReturnValue(bindingResponse);
      onTestFinished(() => fetchBinding.mockRestore());
      const props = renderRow(
        task({ prompt: factorySlackManager.prompt }),
        {},
        { factory: true, watcherBindingCached: false },
      );
      if (menu === "dropdown")
        fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
      else fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
      const item = screen.getByTestId(control);
      act(() => item.focus());
      expect(item).toHaveFocus();
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(screen.getByRole("dialog", { name: "Automation connection" })).toBeVisible();
      await user.keyboard("{Enter}");
      expect(props[handler]).not.toHaveBeenCalled();
      await act(async () => {
        resolveBinding(new Response(JSON.stringify({ data: [], next_cursor: null })));
      });
      await waitFor(() =>
        expect(screen.getByTestId(control)).not.toHaveAttribute("aria-disabled", "true"),
      );
      expect(screen.getByTestId(control)).toHaveFocus();
      expect(screen.getByTestId(control)).toBe(item);
      expect(screen.queryByRole("dialog", { name: "Automation connection" })).toBeNull();
      expect(screen.getByTestId(control)).not.toHaveAttribute("aria-describedby");
      await user.keyboard("{Enter}");
      expect(props[handler]).toHaveBeenCalledExactlyOnceWith(props.task);
    },
  );

  it.each(
    (
      [
        ["active", "task-edit", ["hover", "focus", "click"]],
        ["active", "task-delete", ["focus", "click"]],
        ["active", "task-pause-toggle", ["focus"]],
        ["paused", "task-pause-toggle", ["hover", "focus", "click"]],
      ] as const
    ).flatMap(([state, control, interactions]) =>
      (["dropdown", "context"] as const).flatMap((menu) =>
        interactions.map((interaction) => ({
          state,
          menu,
          control,
          interaction,
        })),
      ),
    ),
  )(
    "explains $control by $interaction in the $menu menu when $state",
    async ({ state, menu, control, interaction }) => {
      const user = userEvent.setup({ skipHover: true });
      const props = renderRow(
        task({ prompt: factorySlackManager.prompt, state }),
        {},
        { factory: true },
      );
      if (menu === "dropdown")
        fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
      else fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
      const item = screen.getByTestId(control);
      if (state === "paused") expect(item).toHaveTextContent("Resume");
      if (interaction === "hover") await user.hover(item.parentElement!);
      else if (interaction === "click") await user.click(item);
      else {
        act(() => item.focus());
        expect(item).toHaveFocus();
        expect(screen.getByRole("dialog", { name: "Automation connection" })).toBeVisible();
        await user.keyboard("{Enter} ");
      }
      expect(
        await screen.findByRole("dialog", { name: "Automation connection" }, { timeout: 2000 }),
      ).toHaveTextContent(
        "This automation is managed by the project's Slack link. Go to the project's Connections → Manage channel links to Pause, Resume, Repair or Unlink it. Unlink removes the watcher.",
      );
      expect(item).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(item);
      expect(props.onEdit).not.toHaveBeenCalled();
      expect(props.onDelete).not.toHaveBeenCalled();
      expect(props.onPauseToggle).not.toHaveBeenCalled();
      if (interaction === "focus") {
        cleanup();
        const ordinary = renderRow(task({ state }), {}, { factory: true });
        if (menu === "dropdown")
          fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
        else fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
        const enabled = screen.getByTestId(control);
        act(() => enabled.focus());
        expect(enabled).toHaveFocus();
        expect(enabled).not.toHaveAttribute("aria-disabled", "true");
        await user.hover(enabled);
        expect(screen.queryByRole("dialog", { name: "Automation connection" })).toBeNull();
        fireEvent.click(enabled);
        const handler =
          control === "task-edit"
            ? ordinary.onEdit
            : control === "task-delete"
              ? ordinary.onDelete
              : ordinary.onPauseToggle;
        expect(handler).toHaveBeenCalled();
      }
    },
  );
});
