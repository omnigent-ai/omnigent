import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { withoutHiddenItems } from "@/components/chat/SideChatPane";
import type { AnyBlock } from "@/lib/blocks";
import type { Bubble } from "@/lib/renderItems";
import type { OttoTranscriptView } from "./ottoChat";
import { ottoRowExtras } from "./ottoSessionPresentation";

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
});
