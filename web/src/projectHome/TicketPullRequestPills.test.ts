import { describe, expect, it } from "vitest";
import type { TicketPullRequestStatus } from "@/lib/factoryApi";
import { ticketPullRequestPills } from "./TicketPullRequestPills";

function status(overrides: Partial<TicketPullRequestStatus> = {}): TicketPullRequestStatus {
  return {
    url: "https://github.com/example/repo/pull/1",
    state: "OPEN",
    is_draft: false,
    merge_state_status: null,
    checks_supported: true,
    checks: { failing: 0, pending: 0, total: 0 },
    ...overrides,
  };
}

const labels = (value: TicketPullRequestStatus) =>
  ticketPullRequestPills(value).map((pill) => pill.label);

describe("ticketPullRequestPills", () => {
  it.each([
    ["passing", { checks: { failing: 0, pending: 0, total: 5 } }, ["Open", "Checks passing"]],
    ["failing", { checks: { failing: 2, pending: 1, total: 5 } }, ["Open", "2 checks failing"]],
    ["one failing", { checks: { failing: 1, pending: 0, total: 5 } }, ["Open", "1 check failing"]],
    ["running", { checks: { failing: 0, pending: 3, total: 5 } }, ["Open", "Checks running"]],
    ["no CI", {}, ["Open"]],
    // Pipeline summaries must preserve manual, skipped and canceled states rather than imply passing.
    ["GitLab success", { pipeline: { status: "success" } }, ["Open", "Pipeline success"]],
    ["GitLab failed", { pipeline: { status: "failed" } }, ["Open", "Pipeline failed"]],
    ["GitLab canceled", { pipeline: { status: "canceled" } }, ["Open", "Pipeline canceled"]],
    ["GitLab skipped", { pipeline: { status: "skipped" } }, ["Open", "Pipeline skipped"]],
    ["GitLab manual", { pipeline: { status: "manual" } }, ["Open", "Pipeline manual"]],
    ["GitLab missing", { pipeline: null }, ["Open", "No pipeline available"]],
    [
      "GitLab unknown",
      { pipeline: { status: "unknown" } },
      ["Open", "Pipeline status unavailable"],
    ],
    [
      "unreadable CI",
      { checks_supported: false, checks: { failing: 1, pending: 0, total: 1 } },
      ["Open"],
    ],
    [
      "draft",
      { is_draft: true, checks: { failing: 0, pending: 1, total: 2 } },
      ["Draft", "Checks running"],
    ],
    [
      "partly read passing",
      { checks: { failing: 0, pending: 0, total: 3, partial: true } },
      ["Open"],
    ],
    [
      "partly read failing",
      { checks: { failing: 1, pending: 0, total: 3, partial: true } },
      ["Open", "1 check failing"],
    ],
    [
      "partly read running",
      { checks: { failing: 0, pending: 2, total: 3, partial: true } },
      ["Open", "Checks running"],
    ],
    [
      "conflicts",
      { merge_state_status: "dirty", checks: { failing: 0, pending: 0, total: 2 } },
      ["Open", "Merge conflicts", "Checks passing"],
    ],
  ] as const)("an open PR with %s CI", (_, overrides, expected) => {
    expect(labels(status(overrides as Partial<TicketPullRequestStatus>))).toEqual(expected);
  });

  it("shows only the final state of a merged or closed PR, even a former draft", () => {
    const checks = { failing: 3, pending: 0, total: 3 };
    expect(labels(status({ state: "MERGED", is_draft: true, checks }))).toEqual(["Merged"]);
    expect(
      labels(status({ state: "CLOSED", is_draft: true, checks, merge_state_status: "DIRTY" })),
    ).toEqual(["Closed"]);
  });
});
