import { describe, expect, it } from "vitest";
import { matchKnownPeople } from "./UserIdCombobox";

const people = [
  { userId: "maria.dan@example.com", displayName: "Maria Dan" },
  { userId: "daniel.kim@example.com", displayName: "Daniel Kim" },
  { userId: "jordan@example.com", displayName: "Jordan" },
  { userId: "dana.lee@example.com", displayName: "Dana Lee" },
];

describe("matchKnownPeople", () => {
  it("puts people whose name or ID starts a word with the query first, ignoring case", () => {
    expect(matchKnownPeople(people, "DAN").map((person) => person.userId)).toEqual([
      "dana.lee@example.com",
      "daniel.kim@example.com",
      "maria.dan@example.com",
      "jordan@example.com",
    ]);
  });

  it("leaves out excluded IDs and matches nobody for an empty query", () => {
    expect(
      matchKnownPeople(people, "dan", ["Daniel.Kim@example.com"]).map((person) => person.userId),
    ).not.toContain("daniel.kim@example.com");
    expect(matchKnownPeople(people, "  ")).toEqual([]);
  });

  it("suggests at most eight people", () => {
    const many = Array.from({ length: 12 }, (_, index) => ({ userId: `dan${index}@example.com` }));
    expect(matchKnownPeople(many, "dan")).toHaveLength(8);
  });
});
