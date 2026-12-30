import { expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type { Ticket } from "@/lib/factoryApi";
import type { ScheduledTask, ScheduledTaskRun } from "@/lib/scheduledTasksApi";
import {
  automationFailures,
  groupFailures,
  mergeTicketSessions,
  sessionFailures,
  ticketFailures,
  type FailureItem,
} from "./failureItems";

const now = 1_800_000_000;
const since = now - 86_400;
const task = {
  id: "daily",
  name: "Nightly triage",
  state: "active",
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
const session = {
  id: "failed",
  title: "Fix login",
  status: "failed",
  created_at: since,
  updated_at: now,
  labels: {},
  permission_level: null,
} satisfies Conversation;

it("keeps a recovered automation's failures, one item per cause", () => {
  const failures = automationFailures(
    [
      { ...run, errorDetail: "New detail" },
      { ...run, errorCode: "unlisted_code", errorDetail: "provider unreachable\nTry later" },
      { ...run, errorCode: "rate_limit_exceeded" },
      // Due earlier but failed later, as overlapping runs can.
      { ...run, finishedAt: now - 100, conversationId: "session", errorDetail: "Old detail" },
      { ...run, scheduledTaskId: "deleted" },
    ],
    [task],
    since,
  );
  expect(failures).toMatchObject([
    {
      reason: "The host was offline.",
      count: 2,
      at: now - 100,
      detail: "New detail",
      sessionId: "session",
      status: "Last run succeeded",
    },
    // Without its own text, the server's message explains the code.
    { reason: "Provider unreachable", cause: "unlisted_code", count: 1 },
    // A run that failed mid-turn has a session's error code.
    { reason: "The model's rate limit was reached. You can retry this turn.", count: 1 },
  ]);
});

it("lists active automations whose last run was skipped for an offline host", () => {
  const offline = {
    ...task,
    createdAt: since,
    lastRunAt: now,
    lastRunStatus: "skipped",
    lastRunErrorCode: "host_offline",
  } as const;
  const failures = automationFailures(
    [run],
    [
      offline,
      { ...offline, id: "skipped" },
      { ...offline, id: "skipped-long-ago", lastRunAt: since - 1 },
      { ...offline, id: "paused", state: "paused" },
    ],
    since,
  );
  expect(failures.map(({ href, at, count, status }) => [href, at, count, status])).toEqual([
    ["/tasks/daily", run.finishedAt, 1, "Last run skipped"],
    ["/tasks/skipped", now, 0, "Last run skipped"],
  ]);
});

it("lists the sessions the sidebar shows as failed, and those that have waited a while", () => {
  const waiting = { ...session, status: "running", blocked_on: "permission" } as const;
  const idleAfter = (id: string, error: string, host_online: boolean) =>
    ({
      ...session,
      id,
      host_online,
      status: "idle",
      labels: { "omnigent.latest_activity_error": error },
    }) as const;
  const failures = sessionFailures(
    [
      session,
      { ...session, id: "covered" },
      { ...waiting, id: "covered", updated_at: now - 3600 },
      idleAfter("reply-was-an-error", "error", true),
      idleAfter("host-went-away", "disconnected", false),
      idleAfter("host-came-back", "disconnected", true),
      { ...session, id: "old", labels: { "omnigent.last_task_error_at": String(since - 1) } },
      { ...waiting, id: "just-asked", updated_at: now - 5 * 60 },
      { ...waiting, id: "waiting", updated_at: now - 5 * 3600 },
    ],
    { since, now, covered: new Set(["covered"]) },
  );
  expect(failures.map(({ sessionId, reason }) => [sessionId, reason])).toEqual([
    ["failed", "The session failed."],
    // Its automation lists the failure, not a question asked since.
    ["covered", "Waiting for your answer or approval."],
    ["reply-was-an-error", "The session failed."],
    ["host-went-away", "The connection to the host dropped unexpectedly."],
    ["waiting", "Waiting for your answer or approval."],
  ]);
});

it("groups sessions by what the failure says, not by a code that covers several", () => {
  const failedWith = (id: string, title: string) => ({
    ...session,
    id,
    labels: {
      "omnigent.last_task_error_code": "native_turn_error",
      "omnigent.last_task_error_title": title,
      "omnigent.last_task_error_remediation": title && `Fix: ${title}`,
    },
  });
  const failures = sessionFailures(
    [failedWith("a", "Sign-in expired"), failedWith("b", "Model retired"), failedWith("c", "")],
    { since, now, covered: new Set() },
  );
  expect(groupFailures(failures).map(({ reason, fix }) => [reason, fix])).toEqual([
    ["Sign-in expired", "Fix: Sign-in expired"],
    ["Model retired", "Fix: Model retired"],
    ["The agent ran into an error during this turn.", undefined],
  ]);
});

it("lists tickets that wait on the viewer or stalled, with the session to look at", () => {
  const ticket = { id: "ticket", title: "Fix login", number: 12, updated_at: now } as Ticket;
  const ask = { reason: "question", question: "Ready to ship?", responders: ["viewer"] };
  const stalled = (id: string, ...states: string[]) => ({
    ...ticket,
    id,
    number: null,
    card_status: {
      observed_at: now,
      receivedAt: now * 1000,
      wait: null,
      agents_total: states.length,
      agents_total_capped: false,
      stall: { idle_since: since, after_s: 300 },
      agents: states.map((state) => ({
        session_id: `${id}-${state}`,
        name: null,
        state,
        last_update: null,
        raised_ask: false,
        can_respond: false,
      })),
    },
  });
  const failures = ticketFailures(
    { id: "p1", name: "Payments" },
    [
      { ...ticket, ask },
      { ...ticket, id: "someone-else", ask: { ...ask, responders: ["other"] } },
      stalled("crashed", "idle", "disconnected", "error"),
      stalled("lost", "idle", "disconnected"),
      stalled("quiet", "idle"),
    ],
    "viewer",
    now * 1000,
  );
  expect(failures.map(({ href, reason, sessionId }) => [href, reason, sessionId])).toEqual([
    ["/projects/p1/T-12", "Waiting for your answer or approval.", undefined],
    [
      "/projects/Payments?projectId=p1&ticket=crashed",
      "The agent on this ticket stopped with an error.",
      "crashed-error",
    ],
    [
      "/projects/Payments?projectId=p1&ticket=lost",
      "The agent on this ticket lost its connection.",
      "lost-disconnected",
    ],
    [
      "/projects/Payments?projectId=p1&ticket=quiet",
      "No agent is working on this ticket.",
      "quiet-idle",
    ],
  ]);
});

it("lists a ticket once, under the cause its agent's session recorded", () => {
  const item = (source: FailureItem["source"], sessionId: string, reason: string) =>
    ({ source, sessionId, reason, cause: reason }) as FailureItem;
  const merged = mergeTicketSessions(
    [
      item("session", "limited", "Spending limit reached"),
      item("session", "unexplained", "The session failed."),
      item("session", "no-ticket", "Sign-in expired"),
    ],
    [
      item("ticket", "limited", "The agent on this ticket stopped with an error."),
      item("ticket", "unexplained", "The agent on this ticket stopped with an error."),
      item("ticket", "healthy", "No agent is working on this ticket."),
    ],
  );
  expect(merged.map(({ source, reason }) => [source, reason])).toEqual([
    ["session", "Sign-in expired"],
    ["ticket", "Spending limit reached"],
    ["ticket", "The agent on this ticket stopped with an error."],
    ["ticket", "No agent is working on this ticket."],
  ]);
});

it("puts the most widespread cause first, and what needs no attention last in its group", () => {
  const [item] = automationFailures([run], [task], since);
  const groups = groupFailures([
    { ...item, key: "recovered", at: now },
    { ...item, key: "paused", at: now - 1, status: "Paused" },
    { ...item, key: "older", at: since, status: "Still failing" },
    { ...item, key: "newer", at: since + 1, status: "Still failing" },
    { ...item, key: "single-old", cause: "old", at: since },
    { ...item, key: "single-new", cause: "new", at: now },
  ]);
  expect(groups.map((group) => group.items.map(({ key }) => key))).toEqual([
    ["newer", "older", "recovered", "paused"],
    ["single-new"],
    ["single-old"],
  ]);
});
