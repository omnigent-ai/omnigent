import type * as ConversationModule from "@/components/ai-elements/conversation";
import { act, fireEvent, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { useState, type ReactNode } from "react";
import { TerminalFirstContextProvider, type TerminalFirstView } from "@/shell/TerminalFirstContext";
import { useChatStore } from "@/store/chatStore";
import { useMessageDeepLink, useMessageDeepLinkChatView } from "./useMessageDeepLink";

const releaseScrollLock = vi.hoisted(() => vi.fn());
vi.mock("@/components/ai-elements/conversation", async (importOriginal) => {
  const actual = await importOriginal<typeof ConversationModule>();
  return {
    ...actual,
    releaseConversationScrollLock: releaseScrollLock,
  };
});

if (!("scrollIntoView" in Element.prototype)) {
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    writable: true,
    value: () => {},
  });
}

const SETTLE_MS = 200;

function wrapperFor(path: string) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/c/:conversationId" element={children} />
        </Routes>
      </MemoryRouter>
    );
  };
}

function terminalWrapperFor(
  path: string,
  {
    initialView = "terminal",
    isTerminalFirst = true,
  }: {
    initialView?: TerminalFirstView;
    isTerminalFirst?: boolean;
  } = {},
) {
  const Router = wrapperFor(path);
  return function Wrapper({ children }: { children: ReactNode }) {
    const [view, setView] = useState<TerminalFirstView>(initialView);
    return (
      <Router>
        <TerminalFirstContextProvider
          value={{
            isClaudeNative: false,
            isNativeWrapper: false,
            isTerminalFirst,
            isShellView: false,
            view,
            setView,
            terminalViewKey: null,
            terminalsAvailable: true,
            terminalStartingUp: false,
          }}
        >
          {children}
          {view === "chat" ? (
            <>
              <div data-message-id="msg_1">hello</div>
              <button type="button" onClick={() => setView("terminal")}>
                Terminal
              </button>
            </>
          ) : (
            <div>Terminal view</div>
          )}
        </TerminalFirstContextProvider>
      </Router>
    );
  };
}

describe("useMessageDeepLink", () => {
  let scrollSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    vi.useFakeTimers();
    releaseScrollLock.mockClear();
    scrollSpy = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    useChatStore.setState({
      flashItemId: null,
      loadingConversation: false,
      hasMoreHistory: false,
      loadingMoreHistory: false,
      historyGeneration: 0,
    });
    document.body.innerHTML = "";
  });

  afterEach(() => {
    scrollSpy.mockRestore();
    document.body.innerHTML = "";
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("scrolls to and flashes the message within its transcript from ?message=", () => {
    document.body.innerHTML = `
      <section id="transcript"><div data-message-id="msg_1">hello</div></section>
      <section><div data-message-id="msg_1">another session</div></section>
    `;
    const root = document.querySelector("#transcript")!;
    renderHook(() => useMessageDeepLink("conv_1", { root }), {
      wrapper: wrapperFor("/c/conv_1?message=msg_1"),
    });

    expect(scrollSpy).toHaveBeenCalledOnce();
    expect(releaseScrollLock).toHaveBeenCalledOnce();
    const target = scrollSpy.mock.contexts[0] as Element;
    expect(target.getAttribute("data-message-id")).toBe("msg_1");
    expect(root.contains(target)).toBe(true);
    act(() => vi.advanceTimersByTime(SETTLE_MS));
    expect(useChatStore.getState().flashItemId).toBe("msg_1");
  });

  it("releases the stick-to-bottom lock before scrolling a tall transcript", () => {
    // Multi-message DOM: target is not the last bubble (the open lands at bottom).
    document.body.innerHTML = `
      <div data-message-id="msg_old">older</div>
      <div data-message-id="msg_mid">middle</div>
      <div data-message-id="msg_new">newest</div>
    `;
    renderHook(() => useMessageDeepLink("conv_1"), {
      wrapper: wrapperFor("/c/conv_1?message=msg_old"),
    });

    expect(releaseScrollLock).toHaveBeenCalledOnce();
    const target = scrollSpy.mock.contexts[0] as Element;
    expect(target.getAttribute("data-message-id")).toBe("msg_old");
    act(() => vi.advanceTimersByTime(SETTLE_MS));
    expect(useChatStore.getState().flashItemId).toBe("msg_old");
  });

  it("pages older history when the target is not yet in the DOM", async () => {
    const loadMoreHistory = vi.fn(async () => {
      useChatStore.setState({ loadingMoreHistory: false, hasMoreHistory: false });
      document.body.innerHTML = `<div data-message-id="old_msg">older</div>`;
      useChatStore.setState((s) => ({ historyGeneration: s.historyGeneration + 1 }));
    });
    useChatStore.setState({
      hasMoreHistory: true,
      loadMoreHistory,
    });

    const { rerender } = renderHook(() => useMessageDeepLink("conv_1"), {
      wrapper: wrapperFor("/c/conv_1?message=old_msg"),
    });

    expect(loadMoreHistory).toHaveBeenCalledOnce();
    await act(async () => {
      await loadMoreHistory.mock.results[0]?.value;
    });
    // Re-run after history lands.
    rerender();
    expect(scrollSpy).toHaveBeenCalled();
    expect(releaseScrollLock).toHaveBeenCalled();
    const target = scrollSpy.mock.contexts.at(-1) as Element;
    expect(target.getAttribute("data-message-id")).toBe("old_msg");
  });

  it("does nothing when ?message= is absent", () => {
    document.body.innerHTML = `<div data-message-id="msg_1">hello</div>`;
    renderHook(() => useMessageDeepLink("conv_1"), {
      wrapper: wrapperFor("/c/conv_1"),
    });
    expect(scrollSpy).not.toHaveBeenCalled();
    expect(releaseScrollLock).not.toHaveBeenCalled();
  });

  it.each(["range change", "mount only", "unmount"])(
    "waits for the virtualizer and mounts a loaded target before paging history (%s)",
    async (notification) => {
      document.body.innerHTML = `
      <section id="transcript"></section>
      <section><div data-message-id="response_1">another session</div></section>
    `;
      const root = document.querySelector("#transcript")!;
      const loadMoreHistory = vi.fn();
      const ensureMessageVisible = vi.fn(() => true);
      useChatStore.setState({ hasMoreHistory: true, loadMoreHistory });
      const { rerender, unmount } = renderHook(
        ({ ready, rangeNonce }) =>
          useMessageDeepLink("conv_1", { ready, rangeNonce, ensureMessageVisible, root }),
        {
          initialProps: { ready: false, rangeNonce: 0 },
          wrapper: wrapperFor("/c/conv_1?message=response_1"),
        },
      );
      expect(ensureMessageVisible).not.toHaveBeenCalled();
      expect(loadMoreHistory).not.toHaveBeenCalled();
      rerender({ ready: true, rangeNonce: 0 });
      expect(ensureMessageVisible).toHaveBeenCalledWith("response_1");
      expect(loadMoreHistory).not.toHaveBeenCalled();
      expect(scrollSpy).not.toHaveBeenCalled();

      if (notification === "unmount") unmount();
      await act(async () => {
        root.innerHTML = '<div data-message-id="response_1">older reply</div>';
        if (notification === "range change") rerender({ ready: true, rangeNonce: 1 });
      });
      if (notification === "unmount") {
        expect(scrollSpy).not.toHaveBeenCalled();
        expect(useChatStore.getState().flashItemId).toBeNull();
        return;
      }
      expect(scrollSpy).toHaveBeenCalledOnce();
      act(() => vi.advanceTimersByTime(SETTLE_MS));
      expect(useChatStore.getState().flashItemId).toBe("response_1");

      if (notification === "mount only") {
        await act(async () => {
          root.append(document.createTextNode("later transcript update"));
        });
        expect(scrollSpy).toHaveBeenCalledOnce();
      }
    },
  );

  it("opens Chat before resolving the message, then permits returning to Terminal", () => {
    const loadMoreHistory = vi.fn();
    useChatStore.setState({ hasMoreHistory: true, loadMoreHistory });
    renderHook(
      () => {
        useMessageDeepLinkChatView("conv_1");
        useMessageDeepLink("conv_1");
      },
      {
        wrapper: terminalWrapperFor("/c/conv_1?message=msg_1"),
      },
    );

    expect(screen.getByText("hello")).toBeInTheDocument();
    expect(loadMoreHistory).not.toHaveBeenCalled();
    expect(scrollSpy).toHaveBeenCalledOnce();
    act(() => vi.advanceTimersByTime(SETTLE_MS));
    expect(useChatStore.getState().flashItemId).toBe("msg_1");

    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByText("Terminal view")).toBeInTheDocument();
    expect(scrollSpy).toHaveBeenCalledOnce();
  });

  it("opens Chat from the Desktop view to show the linked message", () => {
    renderHook(
      () => {
        useMessageDeepLinkChatView("conv_1");
        useMessageDeepLink("conv_1");
      },
      {
        wrapper: terminalWrapperFor("/c/conv_1?message=msg_1", {
          initialView: "desktop",
          isTerminalFirst: false,
        }),
      },
    );

    expect(screen.getByText("hello")).toBeInTheDocument();
    expect(scrollSpy).toHaveBeenCalledOnce();
  });

  it("preserves Terminal view without a message link", () => {
    renderHook(
      () => {
        useMessageDeepLinkChatView("conv_1");
        useMessageDeepLink("conv_1");
      },
      {
        wrapper: terminalWrapperFor("/c/conv_1"),
      },
    );
    expect(screen.getByText("Terminal view")).toBeInTheDocument();
    expect(scrollSpy).not.toHaveBeenCalled();
  });
});
