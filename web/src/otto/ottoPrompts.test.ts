import { describe, expect, it } from "vitest";

import { ottoPromptsFromPending } from "./ottoPrompts";

const ticketCard = {
  version: 1,
  tool: "assistant_ticket_create",
  action: "ticket_create",
  title: "File ticket",
  project: { id: "p1", name: "web-app", board: "factory" },
  fields: [
    { key: "title", label: "Title", value: "Fix the flaky login test" },
    { key: "labels", label: "Labels", value: ["kind: fix", "area: auth"] },
    { key: "priority", label: "Priority", value: 2 },
  ],
  items: [],
  requested_by: "web-app Lead",
  arguments: { project_id: "p1", title: "Fix the flaky login test", priority: 2 },
};

describe("Otto's Ask-first cards", () => {
  it("reads the whole payload of a card, keeping every field", () => {
    const [prompt] = ottoPromptsFromPending([
      { elicitation_id: "e1", params: { message: "Allow?", assistant_card: ticketCard } },
    ]);
    expect(prompt).toEqual({
      elicitationId: "e1",
      title: "File ticket",
      action: "ticket_create",
      project: { id: "p1", name: "web-app" },
      fields: [
        { key: "title", label: "Title", value: "Fix the flaky login test" },
        { key: "labels", label: "Labels", value: ["kind: fix", "area: auth"] },
        { key: "priority", label: "Priority", value: "2" },
      ],
      items: [],
      requestedBy: "web-app Lead",
      exactRequest: JSON.stringify(ticketCard.arguments, null, 2),
      message: null,
    });
  });

  it("lists every session an archive covers, by id when a title is missing", () => {
    const [prompt] = ottoPromptsFromPending([
      {
        elicitation_id: "e2",
        params: {
          assistant_card: {
            ...ticketCard,
            action: "sessions_archive",
            title: "Archive 2 sessions",
            project: null,
            fields: [],
            items: [{ id: "s1", title: "Fix flaky test" }, { id: "s2" }],
          },
        },
      },
    ]);
    expect(prompt.items).toEqual([
      { id: "s1", title: "Fix flaky test" },
      { id: "s2", title: "s2" },
    ]);
    expect(prompt.project).toBeNull();
  });

  it("still shows a prompt without a card, or with a newer card format, so it can be answered", () => {
    const prompts = ottoPromptsFromPending([
      { elicitation_id: "e3", params: { message: "Run assistant_mail?" } },
      {
        elicitation_id: "e4",
        params: { content_preview: "{...}", assistant_card: { version: 2 } },
      },
      { params: { message: "no id" } },
    ]);
    expect(
      prompts.map(({ elicitationId, title, action, message }) => ({
        elicitationId,
        title,
        action,
        message,
      })),
    ).toEqual([
      {
        elicitationId: "e3",
        title: "Otto wants to go ahead",
        action: null,
        message: "Run assistant_mail?",
      },
      { elicitationId: "e4", title: "Otto wants to go ahead", action: null, message: "{...}" },
    ]);
  });

  it("keeps a card whose action this client doesn't know", () => {
    const [prompt] = ottoPromptsFromPending([
      { elicitation_id: "e5", params: { assistant_card: { ...ticketCard, action: "teleport" } } },
    ]);
    expect(prompt).toMatchObject({ title: "File ticket", action: null });
    expect(prompt.fields).toHaveLength(3);
  });
});
