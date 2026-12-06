import { describe, expect, it } from "vitest";
import { TICKET_LABELS_MAX, type ProjectIdentity } from "@/lib/factoryApi";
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

describe("ticket labels", () => {
  it.each([
    [
      "assigns a role by its id",
      ENGINEER.id,
      { add_labels: [{ key: "assignee", value: ENGINEER.id }] },
    ],
    [
      "assigns the default role explicitly",
      "orchestrator",
      { add_labels: [{ key: "assignee", value: "orchestrator" }] },
    ],
    ["clears the assignee for no role", null, { remove_labels: ["assignee"] }],
  ])("%s", (_name, roleId, edit) => {
    expect(assigneeEdit(roleId)).toEqual(edit);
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
    const full = Array.from({ length: TICKET_LABELS_MAX }, (_, index) => ({
      key: `k${index}`,
      value: "",
    }));
    expect(labelProblem([], "  ")).toBe("Enter a label name");
    expect(labelProblem(full, "new")).toBe(`A ticket holds at most ${TICKET_LABELS_MAX} labels`);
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
    ["project:outside-user", null, "project:outside-user"],
    ["ann.lee@example.com", "ann.lee@example.com", "you"],
  ])("names %s as %s sees it", (userId, viewer, name) => {
    expect(personLabel(userId, viewer)).toBe(name);
  });

  it("names an unsegmented id by its capitalized local part", () => {
    expect(personName("x")).toBe("X");
  });
});
