import { cleanup, render } from "@testing-library/react";
import type * as StickToBottomModule from "use-stick-to-bottom";
import { afterEach, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { LatestTurnSpacer } from "./chatBubbleParts";

vi.mock("use-stick-to-bottom", async (importOriginal) => ({
  ...(await importOriginal<typeof StickToBottomModule>()),
  useStickToBottomContext: () => ({ scrollRef: { current: null } }),
}));

afterEach(() => {
  cleanup();
  document.querySelectorAll("[data-test-scroller]").forEach((element) => element.remove());
  vi.restoreAllMocks();
});

it.each(["user", "assistant"] as const)(
  "waits for the latest %s anchor instead of capturing an older mounted row",
  (kind) => {
    const scrollEl = document.createElement("div");
    scrollEl.dataset.testScroller = "";
    Object.defineProperty(scrollEl, "clientHeight", { value: 600 });
    document.body.append(scrollEl);
    const makeAnchor = (id: string, top: number) => {
      const bubble = document.createElement("div");
      bubble.dataset.role = kind;
      const anchor = kind === "user" ? bubble : document.createElement("div");
      if (kind === "user") bubble.dataset.userMessageId = id;
      else {
        bubble.dataset.responseStableId = id;
        anchor.dataset.testid = "assistant-text-section";
        bubble.append(anchor);
      }
      vi.spyOn(anchor, "getBoundingClientRect").mockReturnValue({ top } as DOMRect);
      return bubble;
    };
    scrollEl.append(makeAnchor("older", 0));
    const anchorBubbles: Bubble[] = ["older", "latest"].map((id) =>
      kind === "user"
        ? { kind: "user", itemId: id, content: [{ type: "input_text", text: id }] }
        : {
            kind: "assistant",
            responseId: id,
            stableId: id,
            lifecycle: "completed",
            error: null,
            items: [{ kind: "text", itemId: id, text: id, final: true }],
          },
    );
    const committedUserIds = new Set(kind === "user" ? ["older", "latest"] : []);
    const spacer = (nonce: number) => (
      <LatestTurnSpacer
        scrollElement={scrollEl}
        conversationId={`spacer-${kind}`}
        committedUserIds={committedUserIds}
        hasCommittedAnchor
        replyInProgress
        anchorBubbles={anchorBubbles}
        remeasureNonce={nonce}
      />
    );
    const view = render(spacer(0));
    const element = view.container.querySelector<HTMLElement>("[aria-hidden]")!;
    vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
      top: 400,
      bottom: 400,
    } as DOMRect);

    const latest = makeAnchor("latest", 50);
    scrollEl.append(latest);
    if (kind === "assistant") {
      const text = latest.firstElementChild!;
      text.remove();
      view.rerender(spacer(1));
      expect(element.style.height).toBe("");
      latest.append(text);
    }
    view.rerender(spacer(2));
    expect(element.style.height).toBe("154px");

    latest.remove();
    view.rerender(spacer(3));
    expect(element.style.height).toBe("154px");
    scrollEl.append(makeAnchor("latest", 70));
    view.rerender(spacer(4));
    expect(element.style.height).toBe("174px");
  },
);
