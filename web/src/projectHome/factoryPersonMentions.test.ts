// Filters untrusted Factory person-mention metadata at the UI boundary.

import { describe, expect, it } from "vitest";
import type { IdentityPage, ProjectIdentity } from "@/lib/factoryApi";
import { identityRoleMentions, payloadPersonMentions } from "./factoryPersonMentions";

describe("Factory person mentions", () => {
  it("keeps exact roster forms for the shared matcher and rejects incomplete or missing rosters", () => {
    const role = (id: string, name: string, retired = false): ProjectIdentity => ({
      id,
      name,
      retired: retired ? { retired_at: 1, reason: "Retired" } : null,
      is_lead: false,
      instructions: "",
      session_overrides: {},
      active_session_id: null,
      created_by_session_id: null,
      router: false,
    });
    const page: IdentityPage = {
      data: [
        role("engineer", "Omnigent Engineer"),
        role("old", "Engineer Lead", true),
        role("one", "Reviewer"),
        role("two", "REVIEWER"),
        role("sigma", "Σ"),
        role("final-sigma", "ς"),
        role("renamed", "New name"),
      ],
      next_cursor: null,
      router_identity_id: null,
    };
    expect(identityRoleMentions(undefined)).toEqual([]);
    expect(identityRoleMentions({ ...page, next_cursor: "more" })).toEqual([]);
    for (const invalidName of ["", "x".repeat(321)]) {
      expect(
        identityRoleMentions({ ...page, data: [...page.data, role("invalid", invalidName)] }),
      ).toEqual([]);
    }
    expect(identityRoleMentions(page)).toEqual([
      { form: "Omnigent Engineer", label: "Omnigent Engineer", roleId: "engineer" },
      { form: "Engineer Lead", label: "Engineer Lead", roleId: null },
      { form: "Reviewer", label: "Reviewer", roleId: "one" },
      { form: "REVIEWER", label: "REVIEWER", roleId: "two" },
      { form: "Σ", label: "Σ", roleId: "sigma" },
      { form: "ς", label: "ς", roleId: "final-sigma" },
      { form: "New name", label: "New name", roleId: "renamed" },
    ]);
  });

  it("keeps only bounded, unique resolved forms from server payloads", () => {
    const boundaryForm = "f".repeat(320);
    const boundaryLabel = "l".repeat(320);
    expect(payloadPersonMentions({})).toEqual([]);
    expect(
      payloadPersonMentions({
        person_mentions: [
          { form: "ann lee", label: "Ann Lee" },
          { form: "ANN LEE", label: "Duplicate" },
          { form: "", label: "Invalid" },
          { form: "unknown", label: 7 },
          { form: boundaryForm, label: boundaryLabel },
          { form: "x".repeat(321), label: "Too long" },
          { form: "long label", label: "x".repeat(321) },
        ],
      }),
    ).toEqual([
      { form: "ann lee", label: "Ann Lee" },
      { form: boundaryForm, label: boundaryLabel },
    ]);
  });
});
