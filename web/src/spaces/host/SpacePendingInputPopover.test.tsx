import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import type { Conversation } from "@/hooks/useConversations";
import * as viewport from "@/hooks/useIsMobileViewport";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import type { InboxItem } from "@/lib/inbox";
import { collectInboxItems } from "@/lib/inbox";
import {
  resetLocalElicitationResolutionsForTests,
  useLocalElicitationResolutions,
} from "@/lib/localElicitationResolutions";
import * as sessionsApi from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";

import { SpacePendingInputPopover } from "./SpacePendingInputPopover";

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  approve: vi.fn(),
}));
vi.mock("@/hooks/useIsMobileViewport", async (importActual) => ({
  ...(await importActual<typeof viewport>()),
  useIsMobileViewport: vi.fn(() => false),
}));
vi.mock("@/hooks/useIOSNativeKeyboardInset", () => ({
  useIOSNativeKeyboardInset: vi.fn(() => 0),
}));

function conversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: "sess_1",
    title: "Deploy check",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
    ...overrides,
  } as Conversation;
}

function items(row: Conversation, ...messages: [string, string][]): InboxItem[] {
  return collectInboxItems([
    {
      row,
      pendingElicitations: messages.map(([id, message]) => ({
        elicitation_id: id,
        params: { message, mode: "form", requested_schema: {} },
      })),
    },
  ]);
}

function Harness({
  list,
  onClose,
  failed = false,
}: {
  list: InboxItem[];
  onClose: () => void;
  failed?: boolean;
}) {
  const areaRef = useRef<HTMLDivElement>(null);
  return (
    <div ref={areaRef}>
      <SpacePendingInputPopover
        spaceName="Team board"
        title="Deploy check"
        items={list}
        failed={failed}
        snapshotVersionKey="1"
        anchor={{ x: 10, y: 10, width: 40, height: 20 }}
        areaRef={areaRef}
        onClose={onClose}
      />
    </div>
  );
}

/** The space's area stays mounted while the popover opens and closes inside it. */
function ToggledPopover({
  open,
  onClose,
}: {
  open: boolean;
  onClose: (returnFocus: boolean) => void;
}) {
  const areaRef = useRef<HTMLDivElement>(null);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={queryClient}>
      <div ref={areaRef} tabIndex={-1} data-testid="space-frame-host">
        <iframe data-testid="space-frame" title="space" sandbox="allow-scripts" />
        {open && (
          <SpacePendingInputPopover
            spaceName="Board"
            title="Deploy check"
            items={items(conversation(), ["eli_1", "Deploy to staging?"])}
            snapshotVersionKey="1"
            anchor={{ x: 10, y: 10, width: 40, height: 20 }}
            areaRef={areaRef}
            onClose={onClose}
          />
        )}
      </div>
    </QueryClientProvider>
  );
}

function AnsweredIds() {
  const { answeredElicitationIds } = useLocalElicitationResolutions();
  return <output data-testid="answered">{[...answeredElicitationIds].join(",")}</output>;
}

function renderPopover(list: InboxItem[], onClose = vi.fn(), failed = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (next: InboxItem[]) => (
    <QueryClientProvider client={queryClient}>
      <Harness list={next} onClose={onClose} failed={failed} />
      <AnsweredIds />
    </QueryClientProvider>
  );
  const view = render(tree(list));
  return { onClose, setItems: (next: InboxItem[]) => view.rerender(tree(next)) };
}

const armed = () => screen.getByTestId("space-pending-input-cards").hasAttribute("data-armed");
/** A mouse press: down and up on `element`, then its click. */
const press = (element: Element) => {
  fireEvent.pointerDown(element);
  fireEvent.pointerUp(element);
  fireEvent.click(element, { detail: 1 });
};
const waitUntilArmed = () => waitFor(() => expect(armed()).toBe(true));

/** One AskUserQuestion prompt with two questions: framework (React, Vue) and bundler. */
function questionItems(elicitationId: string): InboxItem[] {
  return collectInboxItems([
    {
      row: conversation(),
      pendingElicitations: [
        {
          elicitation_id: elicitationId,
          params: {
            message: "Pick two",
            mode: "form",
            requested_schema: {},
            ask_user_question: {
              questions: [
                {
                  question: "Which framework?",
                  options: [{ label: "React" }, { label: "Vue" }],
                },
                {
                  question: "Which bundler?",
                  options: [{ label: "Vite" }, { label: "esbuild" }],
                },
              ],
            },
          },
        },
      ],
    },
  ]);
}

beforeEach(() => {
  vi.mocked(sessionsApi.approve).mockReset();
  vi.mocked(sessionsApi.approve).mockResolvedValue(
    {} as Awaited<ReturnType<typeof sessionsApi.approve>>,
  );
});

afterEach(() => {
  resetLocalElicitationResolutionsForTests();
  vi.mocked(viewport.useIsMobileViewport).mockReturnValue(false);
});

describe("SpacePendingInputPopover", () => {
  it("shows the session's own card for each waiting prompt, in order", () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"], ["eli_2", "Then prod?"]));

    const popover = screen.getByTestId("space-pending-input-popover");
    expect(popover).toHaveAttribute("aria-label", "Team board needs you");
    // The space and the session's title head the popover; the session's own cards follow.
    expect(within(popover).getByText("Team board needs you")).toBeVisible();
    expect(within(popover).getByText("Deploy check")).toBeVisible();
    const text = popover.textContent ?? "";
    expect(text.indexOf("Deploy to staging?")).toBeGreaterThanOrEqual(0);
    expect(text.indexOf("Then prod?")).toBeGreaterThan(text.indexOf("Deploy to staging?"));
  });

  it("takes no answer from a press right after it opens, then answers through the Inbox's path", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });

    // The space placed it: a follow-up press the viewer meant for the space answers nothing.
    press(approveButton);
    expect(sessionsApi.approve).not.toHaveBeenCalled();

    await waitUntilArmed();
    press(approveButton);

    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith(
        "sess_1",
        "eli_1",
        expect.objectContaining({ action: "accept" }),
      ),
    );
    // The local overlay holds the answer, so the sidebar, the Inbox and the space drop it now.
    await waitFor(() => expect(screen.getByTestId("answered")).toHaveTextContent("eli_1"));
  });

  it("keeps the shell's Cmd/Ctrl+Enter from answering anything while it is open", async () => {
    const submitApproval = vi.fn();
    const previous = useChatStore.getState();
    // The open chat has its own plain approval waiting.
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "e_chat", status: "pending" }],
      submitApproval,
    } as never);
    try {
      renderHook(() => useApproveHotkey(false));
      renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

      fireEvent.keyDown(document.activeElement as Element, { key: "Enter", ctrlKey: true });
      const approveButton = await screen.findByRole("button", {
        name: /^(Accept|Approve|Allow)/,
      });
      fireEvent.keyDown(approveButton, { key: "Enter", ctrlKey: true });

      expect(submitApproval).not.toHaveBeenCalled();
      expect(sessionsApi.approve).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState(previous, true);
    }
  });

  it("a stream of presses 200 ms apart never answers, but a press after a pause does", () => {
    vi.useFakeTimers();
    try {
      renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
      const approveButton = screen.getByRole("button", { name: /^(Accept|Approve|Allow)/ });

      // Each press lands inside the wait that the one before it restarted, so none answers.
      for (let index = 0; index < 4; index += 1) {
        press(approveButton);
        act(() => vi.advanceTimersByTime(200));
      }
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // Once the viewer has paused past the wait, a press answers.
      act(() => vi.advanceTimersByTime(100));
      expect(armed()).toBe(true);
      press(approveButton);
      expect(sessionsApi.approve).toHaveBeenCalledWith(
        "sess_1",
        "eli_1",
        expect.objectContaining({ action: "accept" }),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("answers a tap spaced 300 ms after an early one", () => {
    vi.useFakeTimers();
    try {
      renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
      const approveButton = screen.getByRole("button", { name: /^(Accept|Approve|Allow)/ });

      press(approveButton);
      expect(sessionsApi.approve).not.toHaveBeenCalled();
      act(() => vi.advanceTimersByTime(300));
      press(approveButton);
      expect(sessionsApi.approve).toHaveBeenCalledWith(
        "sess_1",
        "eli_1",
        expect.objectContaining({ action: "accept" }),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the sheet's header above the on-screen keyboard on a phone", () => {
    vi.mocked(viewport.useIsMobileViewport).mockReturnValue(true);
    vi.mocked(useIOSNativeKeyboardInset).mockReturnValue(300);
    try {
      renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
      const popover = screen.getByTestId("space-pending-input-popover");
      expect(popover.style.bottom).toBe("300px");
      expect(popover.style.maxHeight).toContain("100vh - 300px");
      expect(popover.style.maxHeight).toContain("safe-area-inset-top");
    } finally {
      vi.mocked(useIOSNativeKeyboardInset).mockReturnValue(0);
    }
  });

  it("answers a tap on an option's text, not only on its radio", async () => {
    renderPopover(questionItems("eli_q"));
    await waitUntilArmed();

    const optionText = screen.getByText("Vue");
    fireEvent.pointerDown(optionText);
    fireEvent.pointerUp(optionText);
    fireEvent.click(optionText, { detail: 1 });

    expect(screen.getByLabelText(/^Vue/)).toBeChecked();
  });

  it("arms once when controlled radios re-render without changing the content", async () => {
    vi.useFakeTimers();
    try {
      const list = questionItems("eli_radio_rerender");
      const { setItems } = renderPopover(list);
      await act(async () => {});
      const cards = screen.getByTestId("space-pending-input-cards");
      const changes: MutationRecord[] = [];
      const observer = new MutationObserver((records) => changes.push(...records));
      observer.observe(cards, { attributes: true, attributeFilter: ["data-armed"] });
      try {
        await act(async () => {
          vi.advanceTimersByTime(250);
        });
        expect(armed()).toBe(true);
        setItems(list);
        await act(async () => {});
        await act(async () => {
          vi.advanceTimersByTime(1000);
        });
        expect(armed()).toBe(true);
        expect(changes).toHaveLength(1);
      } finally {
        observer.disconnect();
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores transient radio attribute rewrites but re-arms for a lasting change", async () => {
    renderPopover(questionItems("eli_radio_attributes"));
    await waitUntilArmed();
    const first = screen.getByLabelText(/^React/) as HTMLInputElement;
    const second = screen.getByLabelText(/^Vue/) as HTMLInputElement;
    const name = first.name;

    await act(async () => {
      first.name = "";
      first.name = name;
      first.type = "radio";
    });
    expect(armed()).toBe(true);

    await act(async () => {
      first.name = "";
      first.name = name;
      second.name = `${name}-changed`;
    });
    expect(armed()).toBe(false);

    await waitUntilArmed();
    await act(async () => {
      first.name = "";
      first.name = name;
      first.name = `${name}-changed`;
    });
    expect(armed()).toBe(false);

    await waitUntilArmed();
    await act(async () => {
      first.setAttribute("aria-label", "Changed option");
    });
    expect(armed()).toBe(false);
  });

  it("doesn't count a press that went down before it armed and came up after", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });

    fireEvent.pointerDown(approveButton);
    await waitUntilArmed();
    fireEvent.pointerUp(approveButton);
    fireEvent.click(approveButton, { detail: 1 });

    expect(sessionsApi.approve).not.toHaveBeenCalled();
  });

  it("re-arms on any change inside it: Next turning into Submit, a late card, a resize", async () => {
    const resized: (() => void)[] = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resized.push(callback);
        }
        observe() {}
        disconnect() {}
      },
    );
    try {
      // A late card: opened while the prompts load, armed, then the card arrives.
      const { setItems } = renderPopover([]);
      await waitUntilArmed();
      setItems(questionItems("eli_q"));
      // The DOM change is seen as it settles.
      await waitFor(() => expect(armed()).toBe(false));
      await waitUntilArmed();

      // Pick an answer (a press once armed goes through, and its change re-arms the popover).
      press(screen.getByLabelText(/^Vue/));
      await waitFor(() => expect(screen.getByLabelText(/^Vue/)).toBeChecked());
      await waitUntilArmed();

      // Next turns into Submit in the same place: the change re-arms, so the second press
      // (inside the quiet interval) submits nothing, though Submit is enabled.
      press(screen.getByTestId("ask-user-question-next"));
      await waitFor(() => expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled());
      press(screen.getByTestId("ask-user-question-submit"));
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // A resize re-arms too.
      await waitUntilArmed();
      act(() => resized.forEach((callback) => callback()));
      expect(armed()).toBe(false);
      press(screen.getByTestId("ask-user-question-submit"));
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // Down on one control and up on another counts for neither.
      await waitUntilArmed();
      fireEvent.pointerDown(screen.getByTestId("ask-user-question-submit"));
      fireEvent.pointerUp(screen.getByTestId("ask-user-question-prev"));
      fireEvent.click(screen.getByTestId("ask-user-question-submit"), { detail: 1 });
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // Only the guard held those presses: a quiet press on Submit answers.
      await waitUntilArmed();
      press(screen.getByTestId("ask-user-question-submit"));
      await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(1));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("says an answer wasn't sent when the viewer is offline, and resends it on Retry", async () => {
    vi.mocked(sessionsApi.approve).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });
    await waitUntilArmed();

    press(approveButton);
    expect(await screen.findByTestId("approval-send-failure")).toHaveTextContent(
      "Not sent. You're offline.",
    );

    // The notice changes the popover, so Retry is pressed once it has armed again.
    await waitUntilArmed();
    press(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(2));
    expect(vi.mocked(sessionsApi.approve).mock.calls[1]).toEqual([
      "sess_1",
      "eli_1",
      expect.objectContaining({ action: "accept" }),
    ]);
  });

  it("lets a keyboard press through: focus reaches its controls only by the viewer's own action", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    // It takes focus itself, outside the cards: Enter there answers nothing.
    fireEvent.keyDown(document.activeElement as Element, { key: "Enter" });
    expect(sessionsApi.approve).not.toHaveBeenCalled();

    // A keyboard click on a control the viewer moved focus to (no pointer detail) counts.
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });
    act(() => approveButton.focus());
    expect(document.activeElement).toBe(approveButton);
    fireEvent.click(approveButton, { detail: 0 });
    await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(1));
  });

  it("closes when focus goes back into the space's frame", async () => {
    const { onClose } = renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const frame = document.createElement("iframe");
    document.body.append(frame);
    try {
      frame.focus();
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      await waitFor(() => expect(onClose).toHaveBeenCalled());
    } finally {
      frame.remove();
    }
  });

  it("closes on Escape, the close button and a click outside it", () => {
    const { onClose } = renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

    // It takes focus when it opens, so Escape reaches it from the page.
    expect(document.activeElement).toBe(screen.getByTestId("space-pending-input-popover"));
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.pointerDown(document.body);

    // Escape and Close ask for focus back; a click outside leaves it where the viewer put it.
    expect(onClose.mock.calls).toEqual([[true], [true], [false]]);
  });

  it("hands focus to the space container when an answer removes it while focus is inside it", () => {
    const onClose = vi.fn();
    const { rerender } = render(<ToggledPopover open onClose={onClose} />);
    const frameHost = screen.getByTestId("space-frame-host");
    const frame = screen.getByTestId("space-frame") as HTMLIFrameElement;
    const hostFocusSpy = vi.spyOn(frameHost, "focus");
    const frameFocusSpy = vi.spyOn(frame, "focus");

    // The popover takes focus on mount; removing it (as an answer does) moves focus to the
    // space's container, not the iframe, so Tab enters the space without granting a gesture.
    rerender(<ToggledPopover open={false} onClose={onClose} />);

    expect(hostFocusSpy).toHaveBeenCalledTimes(1);
    expect(frameFocusSpy).not.toHaveBeenCalled();
  });

  it("leaves focus where a click outside put it when the popover is removed", () => {
    const onClose = vi.fn();
    const { rerender, unmount } = render(<ToggledPopover open onClose={onClose} />);
    const frameHost = screen.getByTestId("space-frame-host");
    const focusSpy = vi.spyOn(frameHost, "focus");
    const elsewhere = document.createElement("input");
    document.body.append(elsewhere);
    act(() => elsewhere.focus());

    // The viewer clicked elsewhere, which closes the popover and leaves focus on that element.
    rerender(<ToggledPopover open={false} onClose={onClose} />);

    expect(focusSpy).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(elsewhere);
    elsewhere.remove();
    unmount();

    // If a focused child inside the popover is removed (focus falls back to body) and the viewer
    // then moves focus to an outside control without a pointerdown, unmount must not steal it.
    const onClose2 = vi.fn();
    const view2 = render(<ToggledPopover open onClose={onClose2} />);
    const frameHost2 = view2.getByTestId("space-frame-host");
    const focusSpy2 = vi.spyOn(frameHost2, "focus");
    const closeBtn = view2.getByRole("button", { name: "Close" });
    act(() => closeBtn.focus());
    // Removing the focused child drops focus to document.body without an outside-node blur.
    act(() => {
      closeBtn.remove();
      document.body.focus();
    });
    const shortcutTarget = document.createElement("input");
    document.body.append(shortcutTarget);
    act(() => shortcutTarget.focus());

    view2.rerender(<ToggledPopover open={false} onClose={onClose2} />);

    expect(focusSpy2).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(shortcutTarget);
    shortcutTarget.remove();
  });

  it("says so when the session's prompts couldn't be loaded, instead of loading forever", () => {
    renderPopover([], vi.fn(), true);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t load what this session is waiting for",
    );
    expect(screen.queryByText("Loading…")).toBeNull();
  });

  it("is a sheet along the bottom on a phone", () => {
    vi.mocked(viewport.useIsMobileViewport).mockReturnValue(true);
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

    const popover = screen.getByTestId("space-pending-input-popover");
    expect(popover.className).toContain("fixed");
    expect(popover.className).toContain("bottom-0");
    expect(popover.className).toContain("pb-[var(--omnigent-safe-bottom)]");
    expect(popover.style.left).toBe("");
  });
});
