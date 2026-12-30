import { expect, it } from "vitest";
import type { FactoryStage, Ticket } from "@/lib/factoryApi";
import type { ScheduledTask, ScheduledTaskRun } from "@/lib/scheduledTasksApi";
import { wireListRow } from "@/test/sessionListWire";
import {
  automationFailures,
  groupFailures,
  ticketFailures,
  withRecordedCauses,
  type FailureItem,
} from "./failureItems";

const now = 1_800_000_000;
const since = now - 86_400;
const OFFLINE = "The host was offline.";
const RATE_LIMIT = "The model's rate limit was reached. You can retry this turn.";
const WAITING = "Waiting for your answer or approval.";

const task = {
  id: "nightly",
  name: "Nightly triage",
  state: "active",
  sessionMode: "new",
  lastRunAt: now,
  lastRunStatus: "succeeded",
} as ScheduledTask;
const run = {
  status: "failed",
  scheduledTaskId: task.id,
  errorCode: "host_offline",
  errorDetail: null,
  finishedAt: now - 200,
  conversationId: null,
} as ScheduledTaskRun;

/** A session that hit a rate limit *age* seconds ago, started by the automation *startedBy*. */
const failedSession = (id: string, age: number, startedBy = "") =>
  wireListRow(id, {
    status: "failed",
    updated_at: now - age,
    labels: {
      "omnigent.scheduled_task_origin": startedBy,
      "omnigent.last_task_error_code": "rate_limit_exceeded",
    },
  });

it("keeps a recovered automation's failed runs, one item per cause", () => {
  const runs = [
    run,
    { ...run, errorCode: "unlisted_code", errorDetail: "provider unreachable\nTry later" },
    { ...run, errorCode: "rate_limit_exceeded" },
    // Due earlier but failed later, as overlapping runs can.
    { ...run, finishedAt: now - 100, conversationId: "session" },
    { ...run, scheduledTaskId: "deleted" },
  ];
  expect(automationFailures(runs, [], [task], { since, now })).toMatchObject([
    { reason: OFFLINE, count: 2, at: now - 100, sessionId: "session" },
    // Without its own text, the server's message explains the code.
    { reason: "Provider unreachable", cause: "unlisted_code", count: 1 },
    { reason: RATE_LIMIT, count: 1, status: "Last run succeeded" },
  ]);
});

it("counts the failed or long-waiting sessions an automation started or continues", () => {
  const digest = { ...task, id: "digest", name: "Digest", sessionMode: "continue" } as const;
  const asked = { status: "running", blocked_on: "permission" } as const;
  const failures = automationFailures(
    [
      { ...run, conversationId: "covered" },
      {
        ...run,
        scheduledTaskId: "digest",
        errorCode: "rate_limit_exceeded",
        conversationId: "one",
      },
    ],
    [
      failedSession("newest", 100, task.id),
      failedSession("older", 300, task.id),
      failedSession("covered", 100, task.id),
      failedSession("one", 150),
      failedSession("two", 400),
      failedSession("unrelated", 100),
      failedSession("long-ago", 86_401, task.id),
      { ...failedSession("asked", 30 * 60, task.id), ...asked },
      { ...failedSession("just-asked", 60, task.id), ...asked },
    ],
    [task, { ...digest, sessionId: "one" }, { ...digest, id: "weekly", sessionId: "two" }],
    { since, now },
  );
  expect(
    failures.map(({ href, reason, count, sessionId }) => [href, reason, count, sessionId]),
  ).toEqual([
    ["/tasks/nightly", RATE_LIMIT, 2, "newest"],
    ["/tasks/nightly", OFFLINE, 1, "covered"],
    ["/tasks/digest", RATE_LIMIT, 1, "one"],
    ["/tasks/weekly", RATE_LIMIT, 1, "two"],
    ["/tasks/nightly", WAITING, 1, "asked"],
  ]);
});

it.each([
  [{ lastRunAt: now - 200 }, null],
  [{ lastRunAt: now }, "Last run succeeded"],
  [{ lastRunStatus: "failed" }, "Still failing"],
  [{ state: "paused" }, "Paused"],
] as const)("doesn't take a run for a success once its session failed: %o", (change, status) => {
  const sessions = [failedSession("session", 100, task.id)];
  const [item] = automationFailures([], sessions, [{ ...task, ...change }], { since, now });
  expect(item.status).toBe(status);
});

it("lists active automations whose last run was skipped for an offline host", () => {
  const skipped = { ...task, lastRunStatus: "skipped", lastRunErrorCode: "host_offline" } as const;
  const tasks = [
    skipped,
    { ...skipped, id: "digest" },
    { ...skipped, id: "long-ago", lastRunAt: since - 1 },
    { ...skipped, id: "paused", state: "paused" },
  ] as const;
  const failures = automationFailures([run], [], tasks, { since, now });
  expect(failures.map(({ href, at, count, status }) => [href, at, count, status])).toEqual([
    ["/tasks/nightly", now - 200, 1, "Last run skipped"],
    ["/tasks/digest", now, 0, "Last run skipped"],
  ]);
});

/** A ticket nobody is assigned to, whose agents were last active *age* seconds ago. */
const ticket = (id: string, agents: [state: string, age: number][], more: object = {}) =>
  ({
    id,
    title: "Add retries",
    number: 12,
    stage_id: "open",
    updated_at: now,
    card_status: {
      observed_at: now,
      agents: agents.map(([state, age]) => ({ session_id: state, state, last_update: now - age })),
      stall: null,
    },
    ...more,
  }) as Ticket;
const boardFailures = (tickets: Ticket[]) =>
  ticketFailures(tickets, {
    board: "Payments",
    stages: [
      { id: "open", is_complete: false },
      { id: "done", is_complete: true },
    ] as FactoryStage[],
    search: new URLSearchParams("tab=failures"),
    viewerId: "viewer",
    nowMs: now * 1000,
  });

it("lists an unfinished ticket as soon as its agent stops, unless another took over", () => {
  const failures = boardFailures([
    ticket("stopped", [
      ["idle", 90],
      ["error", 60],
    ]),
    ticket("offline", [["disconnected", 60]]),
    ticket("replaced", [
      ["idle", 60],
      ["error", 90],
    ]),
    ...["running", "waiting", "unknown"].map((state) =>
      ticket(state, [
        ["error", 60],
        [state, 90],
      ]),
    ),
    ticket("finished", [["error", 60]], { stage_id: "done" }),
  ]);
  expect(failures).toMatchObject([
    {
      title: "T-12 Add retries",
      href: "?tab=failures&ticket=stopped",
      reason: "The agent on this ticket stopped with an error.",
      at: now - 60,
      sessionId: "error",
    },
    { reason: "The agent on this ticket lost its connection." },
  ]);
});

it("lists tickets that wait on the viewer or that nobody works on", () => {
  const ask = { reason: "question", question: "Which region?", responders: ["viewer"] };
  const stalled = ticket("stalled", [["idle", 60]]);
  stalled.card_status!.stall = { idle_since: since, after_s: 1800 };
  const failures = boardFailures([
    ticket("asks", [], { ask }),
    ticket("asks-others", [], { ask: { ...ask, responders: ["other"] } }),
    ticket("approval", [["waiting for approval", 30 * 60]]),
    ticket("just-asked", [["waiting for approval", 60]]),
    stalled,
  ]);
  expect(failures.map(({ key, reason, at }) => [key, reason, at])).toEqual([
    ["ticket:asks", WAITING, now],
    ["ticket:approval", WAITING, now - 30 * 60],
    ["ticket:stalled", "No agent is working on this ticket.", since],
  ]);
});

it("explains a stopped agent with what its session recorded, if anything", () => {
  const items = boardFailures([ticket("stopped", [["error", 60]])]);
  expect(withRecordedCauses(items, [failedSession("error", 50)])).toMatchObject([
    { reason: RATE_LIMIT, at: now - 60 },
  ]);
  expect(withRecordedCauses(items, [wireListRow("error", { status: "failed" })])).toEqual(items);
});

it("puts the most widespread cause first, and what recovered last in its group", () => {
  const item = (cause: string, at: number, status = "") =>
    ({ cause, reason: cause, at, status }) as FailureItem;
  const recovered = item("limit", 5, "Last run succeeded");
  const groups = groupFailures([recovered, item("limit", 1), item("sign-in", 2), item("host", 9)]);
  expect(groups.map(({ cause, items }) => [cause, items.map(({ at }) => at)])).toEqual([
    ["limit", [1, 5]],
    ["host", [9]],
    ["sign-in", [2]],
  ]);
});
