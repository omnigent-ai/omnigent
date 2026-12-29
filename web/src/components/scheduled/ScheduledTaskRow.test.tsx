// Tests for ScheduledTaskRow: the server-sourced next-run text and the ⋯ menu
// actions (Run now / Pause-Resume / Edit / Share / Clone / Delete) dispatching their callbacks.
//
// The row is fully props-driven, so these render it directly with a built task
// object — no hook mocking needed. The ⋯ menu is a Radix dropdown; opening it
// uses pointerDown on the trigger (matching the TasksPage tests).

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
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
    staleTips = false,
  }: { detailPage?: boolean; factory?: boolean; staleTips?: boolean } = {},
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
  render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { automations_v2: detailPage, factory, automation_stale_tips: staleTips },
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

describe("stale automation indicator", () => {
  const NOW_SECONDS = Math.floor(NOW.getTime() / 1000);
  const DAY = 24 * 60 * 60;
  const stale = () => task({ lastAccessedAt: NOW_SECONDS - 20 * DAY });

  it("shows a passive hint on a stale automation when the flag is on", () => {
    // The detail page flag makes the row body a <button>, the case that must not nest a control.
    renderRow(stale(), {}, { staleTips: true, detailPage: true });
    const indicator = screen.getByTestId("task-stale-indicator");
    expect(indicator).toHaveTextContent("Not accessed in 2+ weeks");
    expect(indicator).toHaveAttribute(
      "title",
      "Tip: pause this automation if you no longer need it",
    );
    expect(indicator.closest("button")).not.toBeNull();
    expect(indicator.querySelector("button, a, input, [role='button']")).toBeNull();
  });

  it.each([
    ["the flag is off", stale(), {}],
    ["the automation was opened recently", task({ lastAccessedAt: NOW_SECONDS - DAY }), {}],
    ["access tracking is omitted", task({ lastAccessedAt: undefined }), {}],
    ["the automation is paused", { ...stale(), state: "paused" as const }, {}],
    ["the automation is shared with the viewer", { ...stale(), viewerRole: "viewer" as const }, {}],
  ])("hides the hint when %s", (_reason, candidate, handlers) => {
    renderRow(candidate, handlers, { staleTips: _reason !== "the flag is off" });
    expect(screen.queryByTestId("task-stale-indicator")).toBeNull();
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

describe("host offline label", () => {
  it.each(["host_offline", "no_online_host"])(
    "labels a run skipped with %s, without a failure warning",
    (lastRunErrorCode) => {
      renderRow(task({ lastRunStatus: "skipped", lastRunErrorCode }));
      expect(screen.getByTestId("task-host-offline-label")).toHaveTextContent("Host offline");
      expect(screen.queryByRole("img", { name: "Last run failed" })).toBeNull();
    },
  );

  it.each([
    ["failed", "host_offline"],
    ["skipped", "task_paused"],
    ["skipped", null],
    ["succeeded", null],
  ] as const)("is not shown for a %s run with code %s", (lastRunStatus, lastRunErrorCode) => {
    renderRow(task({ lastRunStatus, lastRunErrorCode }));
    expect(screen.queryByTestId("task-host-offline-label")).toBeNull();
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

// Dismissing an explanation must release the page for the next unrelated action.
describe("watcher tooltip dismissal", () => {
  function UnrelatedControl() {
    const [clicked, setClicked] = useState(false);
    return (
      <button type="button" onClick={() => setClicked(true)}>
        {clicked ? "Unrelated action completed" : "Unrelated action"}
      </button>
    );
  }

  it("keeps a touch long-press in the dropdown from opening the row context menu", async () => {
    renderRow(task({ viewerRole: "owner", managedBy: { kind: "unverified" } }));
    fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
    const edit = await screen.findByTestId("task-edit");
    const dropdown = screen.getByRole("menu");
    const started = performance.now();
    fireEvent.pointerDown(edit, { pointerType: "touch", pointerId: 1, button: 0 });
    // Radix opens the context menu after 700 ms; keep this touch down beyond it.
    await waitFor(() => expect(performance.now() - started).toBeGreaterThan(850), {
      timeout: 2000,
    });
    expect(screen.getAllByRole("menu")).toHaveLength(1);
    expect(screen.getByRole("menu")).toBe(dropdown);
    expect(document.querySelector('[data-slot="context-menu-content"]')).toBeNull();
    fireEvent.pointerUp(edit, { pointerType: "touch", pointerId: 1, button: 0 });
  });

  it.each([
    ...(["dropdown", "context"] as const).flatMap((menu) =>
      ["outside", "Escape then outside"].map((dismissal) => ({
        menu,
        pointerType: "mouse",
        dismissal,
      })),
    ),
    { menu: "dropdown", pointerType: "keyboard", dismissal: "Escape twice" },
  ])(
    "releases $menu input after $pointerType activation and $dismissal",
    async ({ menu, pointerType, dismissal }) => {
      const user = userEvent.setup();
      renderRow(
        task({
          viewerRole: "owner",
          managedBy: {
            kind: "connection_rule",
            provider: "jira",
            project_id: "0123456789abcdef0123456789abcdef",
            connection_id: "connection",
            watcher: "current",
            slack_channel_id: null,
            run_blocked_reason: "Manage this watcher from Connections.",
          },
        }),
      );
      render(<UnrelatedControl />);
      if (menu === "dropdown")
        fireEvent.pointerDown(screen.getByTestId("task-row-menu"), { button: 0 });
      else fireEvent.contextMenu(screen.getByTestId("scheduled-task-row"));
      const edit = await screen.findByTestId("task-edit");
      if (pointerType === "keyboard") {
        edit.focus();
        await user.keyboard("{Enter}");
      } else
        await user.pointer({
          target: edit,
          keys: "[MouseLeft]",
        });
      expect(await screen.findByRole("tooltip")).toBeVisible();
      if (dismissal !== "outside") {
        await user.keyboard("{Escape}");
        await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
        expect(screen.getByRole("menu")).toBeVisible();
      }
      if (pointerType === "keyboard") await user.keyboard("{Escape}");
      else
        await user.pointer({
          target: document.documentElement,
          keys: "[MouseLeft]",
        });
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      expect(document.body.style.pointerEvents).toBe("");
      const unrelated = screen.getByRole("button", { name: "Unrelated action" });
      await user.click(unrelated);
      expect(screen.getByRole("button", { name: "Unrelated action completed" })).toBeVisible();
    },
  );
});
