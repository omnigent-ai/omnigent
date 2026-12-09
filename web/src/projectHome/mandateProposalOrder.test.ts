import { describe, expect, it } from "vitest";
import type { MandateProposal } from "@/lib/projectsApi";
import {
  mandateProposalAuthor,
  mandateProposalTime,
  newestMandateProposalsFirst,
  supersededMandateProposalIds,
} from "./mandateProposalOrder";

const proposal = (fields: Partial<MandateProposal> & { id: string }): MandateProposal => ({
  text: "Text.",
  created_at: 100,
  session_id: "lead-session",
  mode: "append",
  ...fields,
});

describe("newestMandateProposalsFirst", () => {
  it("puts the newest first, and of two at the same time the one listed later", () => {
    const ordered = newestMandateProposalsFirst([
      proposal({ id: "old", created_at: 100 }),
      proposal({ id: "newest", created_at: 300 }),
      proposal({ id: "tie-first", created_at: 200 }),
      proposal({ id: "tie-second", created_at: 200 }),
    ]);
    expect(ordered.map((item) => item.id)).toEqual(["newest", "tie-second", "tie-first", "old"]);
  });
});

describe("supersededMandateProposalIds", () => {
  it("marks what a later full replacement from the same session overwrites", () => {
    const ids = supersededMandateProposalIds([
      proposal({ id: "older-full", mode: "replace_all", created_at: 100 }),
      proposal({ id: "older-append", created_at: 150 }),
      proposal({ id: "other-session", session_id: "role-session", created_at: 160 }),
      proposal({ id: "newer-full", mode: "replace_all", created_at: 200 }),
      proposal({ id: "after", created_at: 300 }),
    ]);
    expect([...ids].sort()).toEqual(["older-append", "older-full"]);
  });

  it("marks an earlier replacement of the same section only", () => {
    const ids = supersededMandateProposalIds([
      proposal({ id: "git-old", mode: "replace_section", section: "Git", created_at: 100 }),
      proposal({ id: "tests-old", mode: "replace_section", section: "Tests", created_at: 110 }),
      proposal({ id: "append", created_at: 120 }),
      proposal({ id: "git-new", mode: "replace_section", section: "Git ", created_at: 200 }),
    ]);
    expect([...ids]).toEqual(["git-old"]);
  });

  it("ignores newer proposals that are out of date or the owner's own", () => {
    expect(
      supersededMandateProposalIds([
        proposal({ id: "older", created_at: 100 }),
        proposal({ id: "stale-full", mode: "replace_all", stale: true, created_at: 200 }),
      ]).size,
    ).toBe(0);
    expect(
      supersededMandateProposalIds([
        proposal({ id: "owner-old", session_id: null, created_at: 100 }),
        proposal({ id: "owner-full", session_id: null, mode: "replace_all", created_at: 200 }),
      ]).size,
    ).toBe(0);
  });
});

describe("mandateProposalAuthor", () => {
  const project = { main_session_id: "lead-session", owner_user_id: "owner@example.com" };
  const identities = [{ name: "Reviewer", active_session_id: "role-session" }];
  it("names the Lead, a role or an unknown agent for an agent's proposal", () => {
    expect(mandateProposalAuthor(proposal({ id: "a" }), project, identities)).toBe("the Lead");
    expect(
      mandateProposalAuthor(proposal({ id: "b", session_id: "role-session" }), project, identities),
    ).toBe("Reviewer");
    expect(
      mandateProposalAuthor(proposal({ id: "c", session_id: "gone" }), project, identities),
    ).toBe("an agent");
  });

  it("names the person who sent it, and the owner only when the owner did", () => {
    const person = (created_by?: string | null) =>
      proposal({ id: "p", session_id: null, created_by });
    expect(mandateProposalAuthor(person("OWNER@example.com"), project, [])).toBe("the owner");
    expect(mandateProposalAuthor(person("member@example.com"), project, [])).toBe(
      "member@example.com",
    );
    expect(
      mandateProposalAuthor(person("member@example.com"), project, [], "member@example.com"),
    ).toBe("you");
    // Older proposals didn't record their sender.
    expect(mandateProposalAuthor(person(undefined), project, [])).toBe("a person");
    expect(mandateProposalAuthor(person(null), undefined, [])).toBe("a person");
    // A single-user server's projects have no owner id.
    expect(mandateProposalAuthor(person(null), { main_session_id: null }, [])).toBe("the owner");
  });
});

describe("mandateProposalTime", () => {
  it("shows the local date and time with how long ago", () => {
    const now = new Date(2026, 11, 9, 22, 30);
    const twoHoursAgo = new Date(2026, 11, 9, 20, 15).getTime() / 1000;
    const date = new Date(twoHoursAgo * 1000).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
    expect(mandateProposalTime(twoHoursAgo, now)).toBe(`${date} · 2h ago`);
    expect(mandateProposalTime(now.getTime() / 1000 - 5, now)).toMatch(/ · just now$/);
  });

  it("adds the year for a proposal from an earlier year", () => {
    const now = new Date(2026, 0, 2, 9, 0);
    const lastYear = new Date(2025, 11, 30, 9, 0).getTime() / 1000;
    expect(mandateProposalTime(lastYear, now)).toContain("2025");
  });
});
