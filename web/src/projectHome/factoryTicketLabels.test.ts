import { describe, expect, it } from "vitest";
import type { IdentityPage, ProjectIdentity } from "@/lib/factoryApi";
import { ticketRoleCards } from "./FactoryTicketRoles";
import {
  assigneeEdit,
  assigneeIsRole,
  labelProblem,
  orderedLabels,
  personLabel,
  personName,
} from "./factoryTicketLabels";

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

describe("ticket labels", () => {
  it.each([
    [
      "assigns a role by its id",
      ENGINEER.id,
      { add_labels: [{ key: "assignee", value: ENGINEER.id }] },
    ],
    ["clears the assignee for the default role", "orchestrator", { remove_labels: ["assignee"] }],
    ["clears the assignee for no role", null, { remove_labels: ["assignee"] }],
  ])("%s", (_name, roleId, edit) => {
    expect(assigneeEdit(roleId, "orchestrator")).toEqual(edit);
  });

  it("matches an assignee by role id, else by its shown name, but never a removed role", () => {
    const shown = { key: "assignee", value: "Renamed", identity_id: ENGINEER.id };
    expect(assigneeIsRole(shown, ENGINEER)).toBe(true);
    expect(assigneeIsRole({ key: "assignee", value: "engineer" }, ENGINEER)).toBe(true);
    expect(assigneeIsRole({ ...shown, value: "Removed role", removed: true }, ENGINEER)).toBe(
      false,
    );
    // Labels name the Lead by its stored id; the identities API calls it orchestrator.
    const lead = {
      key: "assignee",
      value: "Lead",
      identity_id: "00000000000000000000000000000001",
    };
    expect(assigneeIsRole(lead, LEAD)).toBe(true);
    expect(assigneeIsRole(lead, ENGINEER)).toBe(false);
  });

  it("refuses a blank label and a 21st label, but lets a full ticket replace one", () => {
    const full = Array.from({ length: 20 }, (_, index) => ({ key: `k${index}`, value: "" }));
    expect(labelProblem([], "  ")).toBe("Enter a label name");
    expect(labelProblem(full, "new")).toBe("A ticket holds at most 20 labels");
    expect(labelProblem(full, "k3")).toBeNull();
  });

  it("puts who it needs and who has it first", () => {
    const labels = [
      { key: "kind", value: "ux" },
      { key: "assignee", value: "Engineer" },
      { key: "needs-human", value: "" },
    ];
    expect(orderedLabels(labels).map((label) => label.key)).toEqual([
      "needs-human",
      "assignee",
      "kind",
    ]);
  });

  it.each([
    ["ann.lee@example.com", null, "Ann Lee"],
    ["github:octo", null, "GitHub: octo"],
    ["ann.lee@example.com", "ann.lee@example.com", "you"],
  ])("names %s as %s sees it", (userId, viewer, name) => {
    expect(personLabel(userId, viewer)).toBe(name);
  });

  it("names an unsegmented id by its capitalized local part", () => {
    expect(personName("x")).toBe("X");
  });
});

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
