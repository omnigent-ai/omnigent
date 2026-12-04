import { describe, expect, it } from "vitest";
import type { IdentityPage, ProjectIdentity } from "@/lib/factoryApi";
import { ticketRoleCards } from "./FactoryTicketRoles";

function role(overrides: Partial<ProjectIdentity>): ProjectIdentity {
  return {
    id: "a".repeat(32),
    name: "Engineer",
    is_lead: false,
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    retired: null,
    ...overrides,
  };
}

const LEAD = role({ id: "orchestrator", name: "Lead", is_lead: true, active_session_id: "lead-1" });
const ENGINEER = role({ id: "b".repeat(32), name: "Engineer", active_session_id: "eng-1" });
const IDENTITIES: IdentityPage = {
  data: [LEAD, ENGINEER],
  next_cursor: null,
  router_identity_id: null,
};

describe("ticket role cards", () => {
  it("shows the Lead first, linked sessions by role, then an assigned role not yet linked", () => {
    const writer = role({ id: "c".repeat(32), name: "Writer", active_session_id: "writer-1" });
    const cards = ticketRoleCards({
      identities: { ...IDENTITIES, data: [LEAD, ENGINEER, writer] },
      links: [
        { session_id: "eng-1", involvement: "Fixed the redirect" },
        { session_id: "other-1", involvement: null },
      ],
      labels: [{ key: "assignee", value: "Writer", identity_id: writer.id }],
    });
    expect(
      cards.map((card) => [card.sessionId, card.role?.name ?? null, card.involvement]),
    ).toEqual([
      ["lead-1", "Lead", "Coordinates work and handles questions"],
      ["eng-1", "Engineer", "Fixed the redirect"],
      ["other-1", null, "Linked to this ticket"],
      ["writer-1", "Writer", "Assigned to this ticket"],
    ]);
  });

  it("keeps a role without a session, and shows a linked Lead session once", () => {
    const cards = ticketRoleCards({
      identities: { ...IDENTITIES, data: [{ ...LEAD, active_session_id: null }, ENGINEER] },
      links: [],
      labels: [{ key: "assignee", value: "Engineer", identity_id: ENGINEER.id }],
    });
    expect(cards.map((card) => [card.sessionId, card.role?.name])).toEqual([
      [null, "Lead"],
      ["eng-1", "Engineer"],
    ]);
    const linkedLead = ticketRoleCards({
      identities: IDENTITIES,
      links: [{ session_id: "lead-1", involvement: "Triaged it" }],
      labels: [],
    });
    expect(linkedLead.map((card) => card.involvement)).toEqual(["Triaged it"]);
  });
});
