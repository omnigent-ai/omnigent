// Filters untrusted Factory person-mention metadata at the UI boundary.

import { describe, expect, it } from "vitest";
import { payloadPersonMentions } from "./factoryPersonMentions";

describe("Factory person mentions", () => {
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
