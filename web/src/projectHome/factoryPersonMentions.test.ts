import { describe, expect, it } from "vitest";
import { payloadPersonMentions } from "./factoryPersonMentions";

describe("Factory person mentions", () => {
  it("keeps only bounded, unique resolved forms from server payloads", () => {
    expect(
      payloadPersonMentions({
        person_mentions: [
          { form: "serena ruan", label: "Serena Ruan" },
          { form: "SERENA RUAN", label: "Duplicate" },
          { form: "", label: "Invalid" },
          { form: "unknown", label: 7 },
        ],
      }),
    ).toEqual([{ form: "serena ruan", label: "Serena Ruan" }]);
  });
});
