import { describe, expect, it } from "vitest";
import type { ProjectSummary } from "@/hooks/useConversations";
import { projectRef, resolveProjectRef } from "./projectRoute";

const own: ProjectSummary = { id: "a".repeat(32), name: "Same", owner_user_id: "bob@example.com" };
const shared: ProjectSummary = {
  id: "b".repeat(32),
  name: "Same",
  owner_user_id: "ann@example.com",
};
const solo: ProjectSummary = { id: "c".repeat(32), name: "Solo" };
const label: ProjectSummary = { id: null, name: "Label only" };
const projects = [own, shared, solo, label];

describe("resolveProjectRef", () => {
  it("opens a project by its ID, in any dash or letter case", () => {
    expect(resolveProjectRef(projects, shared.id!)).toEqual({
      kind: "found",
      project: shared,
      byName: false,
    });
    const dashed = `${"B".repeat(8)}-${"B".repeat(4)}-${"B".repeat(4)}-${"B".repeat(4)}-${"B".repeat(12)}`;
    expect(resolveProjectRef(projects, dashed)).toMatchObject({ kind: "found", project: shared });
  });

  it("opens an older name link when one project has that name", () => {
    expect(resolveProjectRef(projects, "Solo")).toEqual({
      kind: "found",
      project: solo,
      byName: true,
    });
    expect(resolveProjectRef(projects, "Label only")).toMatchObject({ project: label });
  });

  it("asks when several projects share the name, and says when none has it", () => {
    expect(resolveProjectRef(projects, "Same")).toEqual({
      kind: "ambiguous",
      matches: [own, shared],
    });
    expect(resolveProjectRef(projects, "Nobody's")).toEqual({ kind: "missing" });
  });
});

describe("projectRef", () => {
  it("names a project by ID, and a label-only project by name", () => {
    expect(projectRef(solo)).toBe(solo.id);
    expect(projectRef(label)).toBe("Label only");
  });
});
