import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { withoutHiddenItems } from "@/components/chat/SideChatPane";
import type { AnyBlock } from "@/lib/blocks";
import { authenticatedFetch } from "@/lib/identity";
import type { Bubble } from "@/lib/renderItems";
import type { OttoTranscriptView } from "./ottoChat";
import { ottoRowExtras } from "./ottoSessionPresentation";
import { renderWithOtto } from "./testUtils";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const block = (itemId: string | null) => ({ type: "text", ctx: { itemId } }) as unknown as AnyBlock;
const row = (stableId: string, itemIds: string[]) =>
  ({ kind: "assistant", stableId, itemIds }) as unknown as Bubble;

describe("Otto in the normal session chat", () => {
  afterEach(cleanup);

  it("leaves out the hidden items' blocks and keeps the rest", () => {
    const blocks = [block("a"), block("b"), block(null)];

    expect(withoutHiddenItems(blocks, new Set(["b"]))).toEqual([blocks[0], blocks[2]]);
    expect(withoutHiddenItems(blocks, undefined)).toBe(blocks);
    expect(withoutHiddenItems(blocks, new Set())).toBe(blocks);
  });

  it("puts receipts and cards under the row that shows their item", () => {
    const view: OttoTranscriptView = {
      hiddenItemIds: new Set(),
      extrasByItemId: new Map([
        [
          "told",
          {
            receipts: [{ id: "r1", direction: "from", label: "web-app Lead", atMs: null }],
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
            suggestions: [],
          },
        ],
      ]),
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
      extrasByItemId: new Map([
        [
          "told",
          {
            receipts: [],
            cards: [],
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
