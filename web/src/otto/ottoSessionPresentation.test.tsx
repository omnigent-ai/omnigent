import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { withoutHiddenItems } from "@/components/chat/SideChatPane";
import type { AnyBlock } from "@/lib/blocks";
import { type ConversationItem, isMessageItem } from "@/lib/conversationItems";
import { authenticatedFetch } from "@/lib/identity";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { type Bubble, buildBubbles } from "@/lib/renderItems";
import { type OttoTranscriptView, ottoTranscriptView } from "./ottoChat";
import { ottoHidesBlock, ottoRowExtras } from "./ottoSessionPresentation";
import { renderWithOtto } from "./testUtils";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const block = (itemId: string | null) => ({ type: "text", ctx: { itemId } }) as unknown as AnyBlock;
const row = (stableId: string, itemIds: string[]) =>
  ({ kind: "assistant", stableId, itemIds, items: [] }) as unknown as Bubble;

let seq = 0;
function said(id: string, role: "user" | "assistant", text: string, responseId: string) {
  seq += 1;
  return {
    id,
    type: "message",
    response_id: responseId,
    status: "completed",
    role,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
    created_at: 1_000 + seq,
  } as ConversationItem;
}

/** A tool call and its output, as Otto's session saves them. */
function used(id: string, name: string, args: unknown, output: unknown, responseId: string) {
  seq += 1;
  const shared = { response_id: responseId, status: "completed", call_id: `toolu-${id}` };
  return [
    {
      ...shared,
      id,
      type: "function_call",
      name,
      arguments: JSON.stringify(args),
      created_at: 1_000 + seq,
    },
    {
      ...shared,
      id: `${id}-out`,
      type: "function_call_output",
      output: JSON.stringify(output),
      created_at: 1_000 + seq,
    },
  ] as ConversationItem[];
}

const FACTORY_ON = {
  object: "assistant.card",
  kind: "you_do_it",
  do: { action: "factory_on", project: { id: "p1", name: "Slack triage", board: "factory" } },
};

/** The rows as they stream in: the runner's own item ids, which the saved items don't share. */
function streamed(items: ConversationItem[]): AnyBlock[] {
  return itemsToBlocks(
    items.map((item) =>
      isMessageItem(item) && item.role === "user" ? item : { ...item, id: `runner-${item.id}` },
    ),
  );
}

/** Otto's rows, built the way the session chat builds them, and what each row adds. */
function rowsOf(items: ConversationItem[], blocks: AnyBlock[]) {
  const view = ottoTranscriptView(items);
  const bubbles = buildBubbles(
    withoutHiddenItems(blocks, view.hiddenItemIds, view.hiddenCallIds),
    null,
  ).filter((bubble) => bubble.kind === "assistant");
  return { bubbles, extras: ottoRowExtras(bubbles, view) };
}

const showsTool = (bubble: Bubble, name: string) =>
  bubble.kind === "assistant" &&
  bubble.items.some((item) => item.kind === "tool" && item.execution.name === name);

describe("Otto in the normal session chat", () => {
  it("keeps an approval prompt from a background turn in view, while hiding the turn", () => {
    const items = [
      {
        ...said("bell", "user", "You have new mail.", "turn-bg"),
        is_meta: true,
      } as ConversationItem,
      ...used(
        "create",
        "sys_scheduled_task_create",
        { name: "Slack mentions intake" },
        {},
        "resp-bg",
      ),
    ];
    const view = ottoTranscriptView(items);
    const prompt = {
      type: "elicitation",
      ctx: { itemId: null, responseId: "resp-bg" },
      elicitationId: "elicit-1",
    } as unknown as AnyBlock;
    const blocks = [...itemsToBlocks(items), prompt];

    const shown = withoutHiddenItems(blocks, view.hiddenItemIds, view.hiddenCallIds).filter(
      (shownBlock) => !ottoHidesBlock(view, ["resp-bg"])(shownBlock),
    );

    expect(shown).toEqual([prompt]);
  });

  afterEach(cleanup);

  it("leaves out the hidden items' blocks and keeps the rest", () => {
    const blocks = [block("a"), block("b"), block(null)];

    expect(withoutHiddenItems(blocks, new Set(["b"]))).toEqual([blocks[0], blocks[2]]);
    expect(withoutHiddenItems(blocks, undefined)).toBe(blocks);
    expect(withoutHiddenItems(blocks, new Set())).toBe(blocks);
  });

  it("shows a card under Otto's reply, outside its folded work, while streaming and after a reload", () => {
    const items = [
      said("asked", "user", "Can you set it up now?", "turn-1"),
      ...used("search", "ToolSearch", { query: "select:x" }, [], "resp-1"),
      ...used("create", "assistant_project_create", { name: "Slack triage" }, {}, "resp-1"),
      ...used(
        "propose",
        "assistant_propose",
        { kind: "you_do_it", title: "Turn on Factory for Slack triage" },
        FACTORY_ON,
        "resp-1",
      ),
      said("reply", "assistant", "Next steps are on the card above.", "resp-1"),
    ];

    for (const blocks of [streamed(items), itemsToBlocks(items)]) {
      const { bubbles, extras } = rowsOf(items, blocks);

      expect(bubbles).toHaveLength(1);
      const [reply] = bubbles;
      expect(showsTool(reply, "assistant_project_create")).toBe(true);
      expect(showsTool(reply, "assistant_propose")).toBe(false);
      expect([...extras.keys()]).toEqual([reply.kind === "assistant" && reply.stableId]);
      renderWithOtto(<>{extras.get(reply.kind === "assistant" ? reply.stableId : "")}</>);
      expect(screen.getByTestId("otto-card")).toHaveTextContent("Turn on Factory for Slack triage");
      expect(screen.getByRole("button", { name: "Turn on Factory" })).toBeInTheDocument();
      cleanup();
    }
  });

  it("shows a card from a turn with nothing else to show on a row of its own", () => {
    const items = [
      said("asked", "user", "Hi", "turn-1"),
      said("hello", "assistant", "Hello.", "resp-1"),
      said("again", "user", "Turn Factory on.", "turn-2"),
      ...used(
        "alone",
        "assistant_propose",
        { kind: "you_do_it", title: "Turn on Factory" },
        FACTORY_ON,
        "resp-2",
      ),
    ];

    for (const blocks of [streamed(items), itemsToBlocks(items)]) {
      const { bubbles, extras } = rowsOf(items, blocks);

      expect(bubbles).toHaveLength(2);
      const cardRow = bubbles[1];
      expect(showsTool(cardRow, "assistant_propose")).toBe(true);
      expect([...extras.keys()]).toEqual([cardRow.kind === "assistant" && cardRow.stableId]);
    }
  });

  it("puts receipts and cards under the row that shows their item", () => {
    const view: OttoTranscriptView = {
      hiddenItemIds: new Set(),
      hiddenCallIds: new Set(),
      backgroundResponseIds: new Set(),
      personResponseIds: new Set(),
      extrasByItemId: new Map([
        [
          "told",
          {
            receipts: [{ id: "r1", direction: "from", label: "web-app Lead", atMs: null }],
            suggestions: [],
          },
        ],
      ]),
      turns: [
        {
          openedBy: null,
          shown: new Set(["told"]),
          cards: [
            {
              id: "c1",
              card: {
                kind: "you_do_it",
                title: "Turn on Factory",
                fields: [],
                requestedBy: null,
                actions: [],
                personAction: null,
              },
            },
          ],
        },
      ],
    };
    const onOpenThread = vi.fn();

    const extras = ottoRowExtras(
      [row("row-1", ["other"]), row("row-2", ["told", "more"])],
      view,
      onOpenThread,
    );

    expect([...extras.keys()]).toEqual(["row-2"]);
    render(<>{extras.get("row-2")}</>);
    expect(screen.getByTestId("otto-receipt")).toHaveTextContent("From web-app Lead");
    expect(screen.getByTestId("otto-card")).toHaveTextContent("Turn on Factory");
    screen.getByTestId("otto-receipt").click();
    expect(onOpenThread).toHaveBeenCalledWith("web-app Lead");
  });

  it("puts a told message's suggestion controls under its row, and Do it sends to Otto", async () => {
    const posted: { url: string; body: unknown }[] = [];
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (init?.method === "POST")
        posted.push({ url: String(url), body: JSON.parse(String(init.body)) });
      const body = String(url) === "/v1/assistant/rules" ? { rules: [], suggestions: {} } : {};
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    const view: OttoTranscriptView = {
      hiddenItemIds: new Set(),
      hiddenCallIds: new Set(),
      backgroundResponseIds: new Set(),
      personResponseIds: new Set(),
      turns: [],
      extrasByItemId: new Map([
        [
          "told",
          {
            receipts: [],
            suggestions: [
              {
                id: "automation_failing:t1",
                text: "Look at the red nightly sync.",
                why: "It failed its last 2 runs.",
                sources: [],
                trigger: { kind: "automation_failing", subject: "t1" },
              },
            ],
          },
        ],
      ]),
    };

    const extras = ottoRowExtras(
      [row("row-1", ["person"]), row("row-2", ["told"])],
      view,
      undefined,
      "otto-1",
    );

    expect([...extras.keys()]).toEqual(["row-2"]);
    renderWithOtto(<>{extras.get("row-2")}</>);
    const suggestion = screen.getByTestId("otto-suggestion");
    expect(suggestion).toHaveTextContent("Look at the red nightly sync.");
    for (const name of ["Snooze", "Dismiss", "Less like this"]) {
      expect(
        within(suggestion).getByRole("button", { name: new RegExp(name) }),
      ).toBeInTheDocument();
    }
    await userEvent.setup().click(within(suggestion).getByRole("button", { name: "Do it" }));
    expect(posted.some((request) => request.url.includes("/v1/sessions/otto-1/"))).toBe(true);
  });
});
