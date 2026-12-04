import { useState, type KeyboardEvent } from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ProjectIdentity } from "@/lib/factoryApi";
import {
  RoleMentionTextarea,
  inCode,
  insertRoleMention,
  mentionRest,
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
    // A role the query names exactly comes first, ahead of longer names listed before it.
    const longerFirst = [role("Engineer Lead"), role("Engineer")];
    expect(roleSuggestions(longerFirst, "engineer").map((each) => each.name)).toEqual([
      "Engineer",
      "Engineer Lead",
    ]);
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
    // Punctuation after the mention keeps its place, with no space before it.
    expect(insertRoleMention("Ask @eng, please", 4, 8, "Engineer").text).toBe(
      "Ask @Engineer, please",
    );
    const names = ["Engineer", "Engineer 2"];
    expect(mentionRest("Ask @Eng, please", 4, 8, names)).toBe(0);
    expect(mentionRest("Ask @Engin.", 4, 8, names)).toBe(2);
    expect(mentionRest("Ask @Engineer 2 now", 4, 8, names)).toBe(7);
  });

  it("finds code, closed or still being typed, where no roles are suggested", () => {
    expect(inCode("Ask @eng", 4)).toBe(false);
    expect(inCode("Run `npm test` then ask @eng", 24)).toBe(false);
    expect(inCode("Quote `@eng", 7)).toBe(true);
    expect(inCode("```\nlog @eng", 8)).toBe(true);
    expect(inCode("```\nlog\n```\nAsk @eng", 16)).toBe(false);
  });
});

function Box({
  roles,
  initial = "",
  onKeyDown,
}: {
  roles: ProjectIdentity[];
  initial?: string;
  onKeyDown?: (event: KeyboardEvent<HTMLTextAreaElement>) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <RoleMentionTextarea
      aria-label="Comment"
      value={value}
      onValueChange={setValue}
      roles={roles}
      onKeyDown={onKeyDown}
    />
  );
}

describe("the role mention box", () => {
  const roles = [role("Engineer"), role("Engineer 2"), role("Lead")];

  it("leaves Ctrl+Enter and an Enter ending an IME composition to the form, with suggestions open", () => {
    const reached: string[] = [];
    const record = (event: KeyboardEvent<HTMLTextAreaElement>) =>
      reached.push(event.ctrlKey || event.metaKey ? `mod+${event.key}` : event.key);
    render(<Box roles={roles} onKeyDown={record} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @eng" } });
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    fireEvent.keyDown(box, { key: "Enter", metaKey: true });
    // An Enter that ends a composition picks nothing, however the browser reports it.
    fireEvent.keyDown(box, { key: "Enter", isComposing: true });
    fireEvent.keyDown(box, { key: "Enter", keyCode: 229 });
    expect(box).toHaveValue("Ask @eng");
    expect(reached).toEqual(["mod+Enter", "mod+Enter", "Enter", "Enter"]);
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
  });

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

  it.each([
    [
      "the whole role name, spaces included,",
      "Ask @Engineer 2 now",
      /^Engineer$/,
      "Ask @Engineer now",
    ],
    ["the whole word", "Ask @Engineer now", /Engineer 2/, "Ask @Engineer 2 now"],
  ])("replaces %s the caret sits in", (_what, initial, pick, picked) => {
    render(<Box roles={roles} initial={initial} />);
    const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Comment" });
    box.focus();
    box.setSelectionRange(8, 8);
    fireEvent.select(box);
    fireEvent.click(screen.getByRole("option", { name: pick }));
    expect(box).toHaveValue(picked);
  });

  it("picks a role typed out in full, even when a longer role starting with it comes first", () => {
    render(<Box roles={[role("Engineer Lead"), role("Engineer")]} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @Engineer" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Engineer ");
  });

  it("suggests nothing for a mention inside code", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Run `npm test @en" } });
    expect(screen.queryByRole("listbox")).toBeNull();
    // The same mention outside code is suggested.
    fireEvent.change(box, { target: { value: "Run `npm test` @en" } });
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
  });

  it("moves through the roles with the arrow keys, and says how many there are", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "@e" } });
    const options = within(screen.getByRole("listbox", { name: "Roles to mention" })).getAllByRole(
      "option",
    );
    expect(options).toHaveLength(3);
    expect(options[2]).toHaveTextContent("Lead");
    expect(screen.getByText("3 roles to mention")).toHaveAttribute("role", "status");
    expect(box).toHaveAttribute("aria-activedescendant", options[0].id);
    fireEvent.keyDown(box, { key: "ArrowDown" });
    expect(box).toHaveAttribute("aria-activedescendant", options[1].id);
    // Up from the first role goes round to the last.
    fireEvent.keyDown(box, { key: "ArrowUp" });
    fireEvent.keyDown(box, { key: "ArrowUp" });
    expect(box).toHaveAttribute("aria-activedescendant", options[2].id);
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("@Lead ");
  });

  it("picks with Tab, but lets Shift+Tab move focus back", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @le" } });
    fireEvent.keyDown(box, { key: "Tab", shiftKey: true });
    expect(box).toHaveValue("Ask @le");
    fireEvent.keyDown(box, { key: "Tab" });
    expect(box).toHaveValue("Ask @Lead ");
  });

  it("offers roles again once someone changes a mention they picked", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @le" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(box).toHaveValue("Ask @Lead ");
    fireEvent.change(box, { target: { value: "Ask @e" } });
    expect(screen.getByRole("listbox", { name: "Roles to mention" })).toBeInTheDocument();
  });

  it("keeps suggestions someone closed closed when they come back to the box", () => {
    render(<Box roles={roles} />);
    const box = screen.getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Ask @e" } });
    fireEvent.keyDown(box, { key: "Escape" });
    fireEvent.blur(box);
    fireEvent.select(box);
    expect(screen.queryByRole("listbox")).toBeNull();
    // Typing on in the same mention keeps it closed too.
    fireEvent.change(box, { target: { value: "Ask @eng" } });
    expect(screen.queryByRole("listbox")).toBeNull();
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
