import { describe, expect, it } from "vitest";

import type { ConversationItem, FunctionCallItem, MessageItem } from "@/lib/conversationItems";
import {
  baseToolName,
  latestTurnIsPersons,
  ottoTranscriptView,
  statusSummary,
  toOttoChatEntries,
  toolStepLabel,
} from "./ottoChat";

let seq = 0;
function message(role: MessageItem["role"], text: string, extra: Partial<MessageItem> = {}) {
  seq += 1;
  return {
    id: `m${seq}`,
    type: "message",
    response_id: "r",
    status: "completed",
    role,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
    created_at: 1_000 + seq,
    ...extra,
  } satisfies MessageItem;
}

function call(name: string, args: unknown): FunctionCallItem {
  seq += 1;
  return {
    id: `c${seq}`,
    type: "function_call",
    response_id: "r",
    status: "completed",
    name,
    arguments: typeof args === "string" ? args : JSON.stringify(args),
    call_id: `call-${seq}`,
    created_at: 1_000 + seq,
  };
}

const doorbell = () => message("user", "You have new mail.", { is_meta: true });

/** A `tell_person` call and the message the server writes for it. */
function told(text: string, refs: unknown[] = []): ConversationItem[] {
  const written = message("assistant", text);
  return [
    call("tell_person", { text, refs }),
    { ...written, content: [...written.content, ...refs] } as MessageItem,
  ];
}

describe("Otto's chat", () => {
  it("shows the person's turn with Otto's reply, one status line and a receipt", () => {
    const entries = toOttoChatEntries([
      message("user", "Ask the Lead to start the build."),
      call("assistant_project_read", { project: "web-app" }),
      call("mcp__omnigent__assistant_send", { to: "web-app Lead", text: "Please start." }),
      message("assistant", "Done. I've asked the web-app Lead."),
    ]);

    expect(entries.map((entry) => entry.kind)).toEqual(["person", "status", "otto"]);
    expect(entries[1]).toMatchObject({
      steps: [{ label: "Read web-app" }, { label: "Messaged web-app Lead" }],
    });
    expect(entries[2]).toMatchObject({
      text: "Done. I've asked the web-app Lead.",
      background: false,
      receipts: [{ direction: "to", label: "web-app Lead" }],
    });
  });

  it("shows only what Otto tells the person in a background turn", () => {
    const entries = toOttoChatEntries([
      doorbell(),
      call("assistant_mail", { since: 0 }),
      message("assistant", "The Lead wants a confirmation; replying now."),
      call("assistant_send", { to: "web-app Lead", text: "Got it." }),
      ...told("The Lead replied: the build is queued.", [
        { type: "receipt", direction: "from", label: "web-app Lead", at: 2_000 },
      ]),
    ]);

    expect(entries).toEqual([
      {
        kind: "otto",
        id: expect.any(String),
        text: "The Lead replied: the build is queued.",
        receipts: [
          { id: expect.any(String), direction: "from", label: "web-app Lead", atMs: 2_000_000 },
        ],
        atMs: expect.any(Number),
        background: true,
      },
    ]);
  });

  it("shows nothing for a background turn in which Otto stays quiet", () => {
    const entries = toOttoChatEntries([
      message("user", "Hi"),
      message("assistant", "Hello."),
      doorbell(),
      call("assistant_mail", {}),
      message("assistant", "Nothing worth a ping."),
    ]);
    expect(entries.map((entry) => entry.kind)).toEqual(["person", "otto"]);
  });

  it("treats input no person wrote as a background turn, even without is_meta", () => {
    const entries = toOttoChatEntries([
      message("user", "[Message from session abc123]\nPlease confirm the build."),
      call("assistant_send", { to: "web-app Lead", text: "Confirmed." }),
      message("assistant", "Confirmed to the Lead."),
      ...told("The Lead asked me to confirm the build; I did."),
      message("user", "[System: timer reminder fired]"),
      message("assistant", "Timer noted."),
      message("user", "Automatic ticket update for project p1\nTicket abc · updated"),
      message("assistant", "Ticket noted."),
      message("user", "Thanks"),
      message("assistant", "Any time."),
    ]);
    expect(entries.map((entry) => ("text" in entry ? entry.text : entry.kind))).toEqual([
      "The Lead asked me to confirm the build; I did.",
      "Thanks",
      "Any time.",
    ]);
    expect(entries[0]).toMatchObject({ kind: "otto", background: true });
  });

  it("keeps expanded skill text inside the person's turn", () => {
    const entries = toOttoChatEntries([
      message("user", "/brief"),
      message("user", "Expanded skill instructions", { is_meta: true, user_authored: true }),
      message("assistant", "Here's your brief."),
    ]);
    expect(entries.map((entry) => entry.kind)).toEqual(["person", "otto"]);
    expect(entries[1]).toMatchObject({ text: "Here's your brief.", background: false });
  });

  it("starts a person turn again after a background one", () => {
    const entries = toOttoChatEntries([
      doorbell(),
      message("assistant", "Working notes"),
      message("user", "What needs me?"),
      message("assistant", "Two things."),
    ]);
    expect(entries.map((entry) => (entry.kind === "otto" ? entry.text : entry.kind))).toEqual([
      "person",
      "Two things.",
    ]);
  });

  it("renders cards Otto proposes, with only in-app links", () => {
    const [entry] = toOttoChatEntries([
      doorbell(),
      call("assistant_propose", {
        kind: "you_do_it",
        title: "Turn on Factory · docs-refresh",
        fields: [{ label: "Mandate", value: "Draft" }, { label: 3 }],
        requested_by: "web-app Lead",
        actions: [
          { label: "Open project settings", href: "/projects/docs-refresh" },
          { label: "Elsewhere", href: "https://example.com/" },
          { label: "Protocol-relative", href: "//example.com/" },
          { label: "Backslash", href: "/\\example.com/" },
        ],
      }),
    ]);
    expect(entry).toMatchObject({
      kind: "card",
      card: {
        kind: "you_do_it",
        title: "Turn on Factory · docs-refresh",
        fields: [{ label: "Mandate", value: "Draft" }],
        requestedBy: "web-app Lead",
        actions: [{ label: "Open project settings", href: "/projects/docs-refresh" }],
      },
    });
  });

  it("tells the person's newest turn from a background one", () => {
    const asked = message("user", "What needs me?");
    expect(latestTurnIsPersons([asked, message("assistant", "Nothing.")])).toBe(true);
    expect(latestTurnIsPersons([asked, doorbell()])).toBe(false);
    expect(
      latestTurnIsPersons([
        asked,
        message("user", "Expanded skill text", { is_meta: true, user_authored: true }),
      ]),
    ).toBe(true);
    const peer = message("user", "[Message from session abc123]\nThe build is queued.");
    expect(latestTurnIsPersons([asked, peer])).toBe(false);
    expect(latestTurnIsPersons([])).toBe(false);
  });

  it("drops malformed calls and receipts instead of showing them", () => {
    const entries = toOttoChatEntries([
      doorbell(),
      call("tell_person", "not json"),
      call("assistant_propose", { kind: "other", title: "Nope" }),
      ...told("Kept", [{ type: "receipt", direction: "sideways", label: "x" }]),
    ]);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ text: "Kept", receipts: [] });
  });

  it("shows a told message by its origin, even when the call isn't in the items", () => {
    const entries = toOttoChatEntries([
      doorbell(),
      message("assistant", "Working note."),
      message("assistant", "The Lead replied: the build is queued.", { origin: "tell_person" }),
    ]);
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "otto",
        text: "The Lead replied: the build is queued.",
        background: true,
      }),
    ]);
  });

  it("shows nothing for a tell the server refused, since nothing was written", () => {
    const entries = toOttoChatEntries([
      doorbell(),
      call("tell_person", { text: "x".repeat(5_000) }),
      message("assistant", "That was too long; I'll keep it for later."),
    ]);
    expect(entries).toEqual([]);
  });

  it("shows a tell once in the person's own turn", () => {
    const entries = toOttoChatEntries([
      message("user", "What did the Lead say?"),
      ...told("The build is queued.", [{ type: "receipt", direction: "from", label: "Lead" }]),
    ]);
    expect(entries.map((entry) => entry.kind)).toEqual(["person", "otto"]);
    expect(entries[1]).toMatchObject({ receipts: [{ direction: "from", label: "Lead" }] });
  });

  it("puts a turn's receipts on its last Otto message", () => {
    const entries = toOttoChatEntries([
      message("user", "Ping both Leads"),
      message("assistant", "On it."),
      call("assistant_send", { to: "Lead A", text: "Hi" }),
      call("assistant_send", { to: "Lead B", text: "Hi" }),
      message("assistant", "Sent to both."),
    ]);
    const ottos = entries.filter((entry) => entry.kind === "otto");
    expect(ottos[0]).toMatchObject({ receipts: [] });
    expect(ottos[1]).toMatchObject({
      receipts: [
        { direction: "to", label: "Lead A" },
        { direction: "to", label: "Lead B" },
      ],
    });
  });

  it("shows an error in the person's turn in plain words", () => {
    const error = {
      id: "e1",
      type: "error",
      response_id: "r",
      status: "failed",
    } as ConversationItem;
    const entries = toOttoChatEntries([message("user", "Hi"), error]);
    expect(entries[1]).toEqual({
      kind: "error",
      id: "e1",
      text: "Something went wrong on my side.",
    });
  });
});

describe("tool labels", () => {
  it("strips server prefixes", () => {
    expect(baseToolName("mcp__omnigent__tell_person")).toBe("tell_person");
    expect(baseToolName("tell_person")).toBe("tell_person");
  });

  it("names steps in plain words", () => {
    expect(toolStepLabel("assistant_overview", {})).toBe("Looked over your projects");
    expect(toolStepLabel("assistant_send", {})).toBe("Sent a message");
    expect(toolStepLabel("sys_scheduled_task_list", {})).toBe("Used scheduled task list");
  });

  it("summarises several steps", () => {
    const step = (label: string) => ({ id: label, label });
    expect(statusSummary([])).toBe("");
    expect(statusSummary([step("Read web-app")])).toBe("Read web-app");
    expect(
      statusSummary([step("Read web-app"), step("Messaged Lead"), step("Listed sessions")]),
    ).toBe("Read web-app and 2 more");
  });

  it("hides Otto's background work in the normal chat, but not what it told the person", () => {
    const asked = message("user", "What needs me?");
    const reply = message("assistant", "Two things.");
    const bell = doorbell();
    const note = message("assistant", "Working note.");
    const [tellCall, toldMessage] = told("The Lead replied.", [
      { type: "receipt", direction: "from", label: "web-app Lead" },
    ]);
    const peer = message("user", "[Message from session abc123]\nThe build is queued.");
    const answered = message("assistant", "Noted.");

    const view = ottoTranscriptView([
      asked,
      reply,
      bell,
      note,
      tellCall,
      toldMessage,
      peer,
      answered,
    ]);

    expect([...view.hiddenItemIds].sort()).toEqual(
      [bell.id, note.id, tellCall.id, peer.id, answered.id].sort(),
    );
    expect(view.extrasByItemId.get(toldMessage.id)?.receipts).toMatchObject([
      { direction: "from", label: "web-app Lead" },
    ]);
  });

  it("keeps the person's own turn, tool calls included, and shows cards under Otto's messages", () => {
    const asked = message("user", "Turn on Factory for docs.");
    const read = call("assistant_project_read", { project: "docs" });
    const reply = message("assistant", "Only you can do that.");
    const proposed = call("assistant_propose", { kind: "you_do_it", title: "Turn on Factory" });
    const nextAsk = message("user", "And the other one?");
    const early = call("assistant_propose", { kind: "you_do_it", title: "Reply on T-12" });
    const after = message("assistant", "Here it is.");

    const view = ottoTranscriptView([asked, read, reply, proposed, nextAsk, early, after]);

    expect([...view.hiddenItemIds].sort()).toEqual([proposed.id, early.id].sort());
    expect(view.extrasByItemId.get(reply.id)?.cards).toMatchObject([
      { id: proposed.id, card: { title: "Turn on Factory" } },
    ]);
    // A card right after the person's message waits for Otto's next shown item.
    expect(view.extrasByItemId.get(after.id)?.cards).toMatchObject([
      { card: { title: "Reply on T-12" } },
    ]);
    expect(view.extrasByItemId.has(nextAsk.id)).toBe(false);
  });
});
