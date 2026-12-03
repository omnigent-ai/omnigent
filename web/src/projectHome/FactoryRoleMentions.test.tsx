import { useState } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { ProjectIdentity } from "@/lib/factoryApi";
import {
  RoleMentionTextarea,
  inCode,
  insertRoleMention,
  roleSuggestions,
} from "./FactoryRoleMentions";

function role(name: string, retired = false): ProjectIdentity {
  return {
    id: name.toLowerCase().replace(/\s+/g, "-"),
    name,
    is_lead: false,
    instructions: "",
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    retired: retired ? { retired_at: 1, reason: "Replaced" } : null,
  } as ProjectIdentity;
}

describe("role mentions", () => {
  const roles = [
    role("Lead"),
    role("Code Reviewer"),
    role("Engineer"),
    role("Release Engineer", true),
  ];

  it("suggests active roles that the query names, those starting with it first", () => {
    expect(roleSuggestions(roles, "eng").map((each) => each.name)).toEqual(["Engineer"]);
    expect(roleSuggestions(roles, "e").map((each) => each.name)).toEqual([
      "Engineer",
      "Lead",
      "Code Reviewer",
    ]);
    expect(roleSuggestions(roles, "")).toHaveLength(3);
  });

  it("replaces the typed mention with the role's name and a space, and puts the caret after it", () => {
    expect(insertRoleMention("Ask @co about it", 4, 7, "Code Reviewer")).toEqual({
      text: "Ask @Code Reviewer about it",
      caret: 18,
    });
    expect(insertRoleMention("Thanks @eng", 7, 11, "Engineer")).toEqual({
      text: "Thanks @Engineer ",
      caret: 17,
    });
  });

  it("finds code, closed or still open, where the server reads no mentions", () => {
    expect(inCode("Ask @eng", 4)).toBe(false);
    expect(inCode("Run `npm test` then ask @eng", 24)).toBe(false);
    expect(inCode("Quote `@eng", 7)).toBe(true);
    expect(inCode("```\nlog @eng", 8)).toBe(true);
    expect(inCode("```\nlog\n```\nAsk @eng", 16)).toBe(false);
  });
});

function Box({ roles, initial = "" }: { roles: ProjectIdentity[]; initial?: string }) {
  const [value, setValue] = useState(initial);
  return (
    <RoleMentionTextarea
      aria-label="Comment"
      value={value}
      onValueChange={setValue}
      roles={roles}
    />
  );
}

afterEach(() => cleanup());

describe("the role mention box", () => {
  const roles = [role("Engineer"), role("Engineer 2"), role("Lead")];

  it("keeps a picked role's mention when a longer role starts with its name", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @eng" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Engineer ");
    // "Engineer " still begins "Engineer 2", but the finished mention stays closed.
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Engineer ");
    // The same holds for a role's name typed out in full, then a space.
    fireEvent.change(box, { target: { value: "Thanks @Engineer " } });
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.change(box, { target: { value: "Thanks @Engineer 2" } });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("replaces the whole word the caret sits in", () => {
    render(<Box roles={roles} initial="Ask @Engineer now" />);
    const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Comment" });
    box.focus();
    box.setSelectionRange(8, 8);
    fireEvent.select(box);
    fireEvent.click(screen.getByRole("option", { name: /Engineer 2/ }));
    expect(box).toHaveValue("Ask @Engineer 2 now");
  });

  it("leaves Enter to a finished mention, and opens again for the next one", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Thanks @lead" } });
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.change(box, { target: { value: "Thanks @lead and @e" } });
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
    // Starting the mention again after clearing it brings the suggestions back.
    fireEvent.change(box, { target: { value: "Thanks @lead and " } });
    fireEvent.change(box, { target: { value: "Thanks @lead and @e" } });
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
  });
});
