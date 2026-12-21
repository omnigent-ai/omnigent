import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import type { MessageContentBlock } from "@/lib/blocks";
import type { Bubble } from "@/lib/renderItems";
import { AUTOMATION_CONTEXT_NOTE } from "@/lib/systemMessage";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { buildRateLimitedBubbles, SessionSharedContext } from "@/components/chat/chatBubbleParts";
import type { QueuedMessage } from "@/store/chatStore";
import { TooltipProvider } from "@/components/ui/tooltip";
import { EditSentMessageContext, type SentMessage } from "@/components/chat/editSentMessage";
import type * as IdentityModule from "@/lib/identity";
import { BtwSidechatAnswer, BubbleView, buildPendingBubbles } from "./ChatPage";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { usePublishComposerCommands } from "@/components/composer/composerHighlight";

// Unmocked, the viewer id is null in jsdom; Edit tests pin who is signed in.
const viewer = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => viewer.id,
}));

// UserBubble renders its text through the same markdown renderer as the
// assistant bubble (FilePathAwareMessageResponse → Streamdown). These tests
// pin that wiring: if the text path reverts to a raw `{text}` string, the
// markdown syntax would render literally and these assertions would fail.

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const FILE_VIEWER_NOOP = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: undefined,
  workspaceRoot: null,
  workspaceHome: null,
};

function userBubble(text: string, overrides: Partial<Extract<Bubble, { kind: "user" }>> = {}) {
  return {
    kind: "user" as const,
    itemId: "u1",
    content: [{ type: "input_text" as const, text }],
    ...overrides,
  };
}

function assistantBubble(
  lifecycle: Extract<Bubble, { kind: "assistant" }>["lifecycle"],
  text = "partial answer",
): Extract<Bubble, { kind: "assistant" }> {
  return {
    kind: "assistant",
    responseId: "codex_turn_123",
    stableId: "msg_1",
    lifecycle,
    error: null,
    items: [{ kind: "text", itemId: "msg_1", text, final: true }],
  };
}

function renderBubble(bubble: Bubble) {
  // File mention pills check the workspace through a query; a /loop run's label
  // explains itself in a tooltip.
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <TooltipProvider>
          <BubbleView bubble={bubble} />
        </TooltipProvider>
      </FileViewerContext.Provider>
    </QueryClientProvider>,
  );
}

describe("UserBubble markdown rendering", () => {
  it.each([false, true])(
    "preserves visible and copied text for modified note=%s",
    async (modified) => {
      const note = modified
        ? AUTOMATION_CONTEXT_NOTE.replace("no one is watching this run.", "include a table.")
        : AUTOMATION_CONTEXT_NOTE;
      const text = `Summarize **today**.\n\n${note}`;
      const writeText = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal("navigator", { clipboard: { writeText } });
      try {
        renderBubble(userBubble(text));
        expect(screen.getByText("today")).toBeInTheDocument();
        if (modified) {
          expect(screen.getByText(/include a table/)).toBeInTheDocument();
        } else {
          expect(screen.queryByText(/no one is watching/)).not.toBeInTheDocument();
        }
        fireEvent.click(screen.getByRole("button", { name: "Copy" }));
        await waitFor(() =>
          expect(writeText).toHaveBeenCalledWith(modified ? text : "Summarize **today**."),
        );
      } finally {
        vi.unstubAllGlobals();
      }
    },
  );

  it("renders **bold** markdown as a strong node, not literal asterisks", () => {
    renderBubble(userBubble("hello **world**"));
    // Streamdown emits bold as an element tagged data-streamdown="strong"
    // (a <span class="font-semibold">, not a literal <strong>). Finding it
    // proves the inline markdown parser ran; a raw-text path would have no
    // such node.
    const bolded = screen.getByText("world");
    expect(bolded.getAttribute("data-streamdown")).toBe("strong");
    // The literal markdown source must NOT survive as text.
    expect(screen.queryByText(/\*\*world\*\*/)).toBeNull();
  });

  it("renders a markdown list as <li> items", async () => {
    renderBubble(userBubble("- first\n- second"));
    // Two list items prove the markdown block parser ran. A raw-text path
    // would render the source as a single line with literal hyphens.
    const first = await screen.findByText("first", { selector: "li, li *" });
    const second = await screen.findByText("second", { selector: "li, li *" });
    expect(first.closest("li")).not.toBeNull();
    expect(second.closest("li")).not.toBeNull();
  });

  it("renders fenced code blocks inside a <pre> wrapper", async () => {
    renderBubble(userBubble("```python\ndef foo():\n    return 1\n```\n"));
    // Mirrors the assistant-side guarantee: fenced code keeps its <pre>
    // wrapper rather than collapsing to inline text.
    const pre = await screen.findByText(/def foo/, { selector: "pre, pre *" });
    expect(pre.closest("pre")).not.toBeNull();
  });

  it("keeps single newlines as <br> line breaks (remark-breaks)", () => {
    const { container } = renderBubble(userBubble("line one\nline two"));
    // The `breaks` prop appends remark-breaks, so a single newline becomes a
    // hard <br>. Without it, CommonMark would collapse the newline to a space
    // and this query would find no <br>. Both lines live in one paragraph.
    expect(container.querySelectorAll("br").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/line one/)).toBeDefined();
    expect(screen.getByText(/line two/)).toBeDefined();
  });

  it("still renders GFM tables — remark-breaks extends, not replaces, the defaults", async () => {
    renderBubble(userBubble("| a | b |\n| - | - |\n| 1 | 2 |"));
    // The regression guard for the extend-not-replace decision: if we had
    // passed [remarkBreaks] alone, Streamdown would drop remark-gfm and this
    // table would render as literal pipe text with no <table>/<td>.
    const cell = await screen.findByText("1", { selector: "td, td *" });
    expect(cell.closest("table")).not.toBeNull();
  });

  it("renders CJK text around explicit inline math", async () => {
    const { container } = renderBubble(userBubble(String.raw`中文 \(\sqrt{x + 1}\) 文本`));

    await waitFor(() => expect(container.querySelector(".katex")).not.toBeNull());
    expect(container.textContent).toContain("中文");
    expect(container.textContent).toContain("文本");
    const katex = container.querySelector(".katex") as HTMLElement;
    expect(katex.querySelector(".sqrt")).not.toBeNull();
    expect(katex.textContent).toContain("x");
    expect(katex.textContent).toContain("1");
  });
});

const PR_REF_FILE_VIEWER = { ...FILE_VIEWER_NOOP, conversationId: "conv_pr" };

function renderWithSessionRepo(children: ReactNode) {
  // GitHub info never arrives over the network; the test seeds the cache.
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise<Response>(() => {})),
  );
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queryClient.setQueryData(["github-info", "conv_pr"], {
    object: "session.github.info",
    available: true,
    repo: { name_with_owner: "acme/app", host: "github.com" },
    workspace_repo: { name_with_owner: "acme/app", host: "github.com" },
    prs: [{ url: "https://github.com/acme/app/pull/4242", host: "github.com", number: 4242 }],
  });
  render(
    <QueryClientProvider client={queryClient}>
      <FileViewerContext.Provider value={PR_REF_FILE_VIEWER}>{children}</FileViewerContext.Provider>
    </QueryClientProvider>,
  );
}

describe("UserBubble pull request references", () => {
  it("links a PR reference to the PR the session links", () => {
    renderWithSessionRepo(<BubbleView bubble={userBubble("See #4242 and acme/lib#7")} />);
    expect(screen.getByRole("link", { name: /#4242/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/4242",
    );
    expect(screen.getByRole("link", { name: /acme\/lib#7/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/lib/pull/7",
    );
  });
});

describe("/btw answer pull request references", () => {
  it("links a PR reference to the PR the session links", () => {
    renderWithSessionRepo(<BtwSidechatAnswer answer="Fixed in #4242." />);
    expect(screen.getByRole("link", { name: /#4242/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/4242",
    );
  });
});

describe("UserBubble loop runs", () => {
  it("labels a message a /loop sent, beside the bubble", () => {
    renderBubble(userBubble("check CI", { origin: "loop" }));
    expect(screen.getByTestId("message-origin")).toHaveTextContent("Loop");
    expect(screen.getByText("check CI")).toBeInTheDocument();
  });

  it("leaves a typed message unlabelled", () => {
    renderBubble(userBubble("check CI"));
    expect(screen.queryByTestId("message-origin")).toBeNull();
  });
});

describe("UserBubble system messages", () => {
  it("keeps hook order stable when a system message becomes a regular message", () => {
    const { rerender } = renderBubble(userBubble("[System: timer build fired]"));
    expect(screen.getByTestId("system-message")).toBeInTheDocument();

    rerender(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BubbleView bubble={userBubble("build finished")} />
      </FileViewerContext.Provider>,
    );

    expect(screen.queryByTestId("system-message")).toBeNull();
    expect(screen.getByText("build finished")).toBeInTheDocument();
  });

  it("renders a steering interrupt as a muted marker and its uploads as their own bubble", () => {
    // The two items a mid-tool-use steer produces, once the pending-input
    // drain stops handing the uploads to the marker: Claude's own interrupt
    // record (text-only) and the user's attachments-only message.
    renderBubble(userBubble("[Request interrupted by user for tool use]"));
    const marker = screen.getByTestId("system-message");
    expect(marker.getAttribute("data-system-kind")).toBe("interrupted");
    expect(marker).toHaveTextContent("Interrupted");
    // The raw record must not survive as user-bubble text.
    expect(screen.queryByText(/\[Request interrupted by user/)).toBeNull();
    expect(screen.queryByTestId("message-bubble")).toBeNull();

    cleanup();

    renderBubble(
      userBubble("[Attached: /tmp/uploads/shot1.png]\n\n[Attached: /tmp/uploads/shot2.png]", {
        content: [
          { type: "input_image", file_id: "file_1", filename: "shot1.png" },
          { type: "input_image", file_id: "file_2", filename: "shot2.png" },
          {
            type: "input_text",
            text: "[Attached: /tmp/uploads/shot1.png]\n\n[Attached: /tmp/uploads/shot2.png]",
          },
        ],
      }),
    );
    // The attachment slots stay in a real bubble while their file URLs load.
    expect(screen.getByTestId("message-bubble")).toBeInTheDocument();
    expect(screen.getByTestId("user-image-attachments").children).toHaveLength(2);
    expect(screen.getByRole("status", { name: "Loading image: shot1.png" })).toHaveClass("size-20");
    expect(screen.getByRole("status", { name: "Loading image: shot2.png" })).toHaveClass("size-20");
    // Upload markers are stripped from the text, and an empty text renders
    // nothing rather than an empty markdown block.
    expect(screen.queryByText(/\[Attached:/)).toBeNull();
    expect(screen.queryByTestId("system-message")).toBeNull();
  });
});

describe("UserBubble image attachments", () => {
  const INLINE_PNG =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

  it("renders an imported inline image that carries no file id", () => {
    // Codex rollouts inline a pasted image as a `data:` URI with no file_id
    // (`session_import/local.py` preserves the block verbatim).
    renderBubble(
      userBubble("look at this", {
        content: [
          { type: "input_text", text: "look at this" },
          { type: "input_image", image_url: INLINE_PNG, filename: "shot.png" },
        ],
      }),
    );

    expect(screen.getByAltText("shot.png")).toHaveAttribute("src", INLINE_PNG);
    expect(screen.getByText("look at this")).toBeInTheDocument();
  });

  it("keeps multiple images above the text bubble in one wrapping row", () => {
    renderBubble(
      userBubble("compare these", {
        content: [
          { type: "input_text", text: "compare these" },
          ...Array.from({ length: 4 }, (_, index) => ({
            type: "input_image" as const,
            image_url: INLINE_PNG,
            filename: `shot-${index + 1}.png`,
          })),
        ],
      }),
    );

    const row = screen.getByTestId("user-image-attachments");
    const content = screen.getByTestId("user-message-content");
    expect(row).toHaveClass("flex-wrap", "justify-end");
    expect(row.querySelectorAll("img")).toHaveLength(4);
    expect(content).toHaveTextContent("compare these");
    expect(content).not.toContainElement(row);
    expect(row.parentElement).toBe(content.parentElement);
  });

  it("shows images without an empty gray bubble when the message has no text", () => {
    renderBubble(
      userBubble("", {
        content: [{ type: "input_image", image_url: INLINE_PNG, filename: "only-shot.png" }],
      }),
    );

    expect(screen.getByRole("button", { name: "Zoom image: only-shot.png" })).toBeInTheDocument();
    expect(screen.getByTestId("user-image-attachments")).toBeInTheDocument();
    expect(screen.queryByTestId("user-message-content")).toBeNull();
  });

  it("keeps file chips and text in the bubble below image attachments", () => {
    renderBubble(
      userBubble("read these", {
        content: [
          { type: "input_image", image_url: INLINE_PNG, filename: "shot.png" },
          { type: "input_file", file_id: "file_1", filename: "notes.pdf" },
          { type: "input_text", text: "read these" },
        ],
      }),
    );

    const row = screen.getByTestId("user-image-attachments");
    const content = screen.getByTestId("user-message-content");
    expect(row).toContainElement(screen.getByRole("img", { name: "shot.png" }));
    expect(content).toHaveTextContent("notes.pdf");
    expect(content).toHaveTextContent("read these");
    expect(content).not.toContainElement(row);
  });

  it("keeps the rest of the message readable when an image block is malformed", () => {
    // The non-fatal fallback: one unusable attachment costs its own preview,
    // never the surrounding transcript.
    renderBubble(
      userBubble("still readable", {
        content: [{ type: "input_image" }, { type: "input_text", text: "still readable" }],
      }),
    );

    expect(screen.getByText("still readable")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Unavailable image" })).toHaveClass("size-20");
  });

  it("reserves a thumbnail slot while an upload is in flight", () => {
    renderBubble(
      userBubble("uploading", {
        content: [
          { type: "input_image", file_id: "pending:shot.png" },
          { type: "input_text", text: "uploading" },
        ],
      }),
    );

    expect(screen.getByText("shot.png")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Uploading image: shot.png" })).toHaveClass(
      "size-20",
    );
    expect(screen.queryByAltText("shot.png")).toBeNull();
  });
});

describe("UserBubble file attachments", () => {
  it("labels a non-image attachment with its filename", () => {
    renderBubble(
      userBubble("read this", {
        content: [
          { type: "input_file", file_id: "file_1", filename: "notes.pdf" },
          { type: "input_text", text: "read this" },
        ],
      }),
    );

    expect(screen.getByText("notes.pdf")).toBeInTheDocument();
    expect(screen.getByText("read this")).toBeInTheDocument();
  });

  // An imported transcript is copied verbatim server-side, so a file block can
  // carry any type; a non-string label would throw "Objects are not valid as a
  // React child" and blank the whole transcript.
  it.each([
    ["an object filename", { type: "input_file", filename: { name: "notes.pdf" } }],
    ["a numeric file id", { type: "input_file", file_id: 42 }],
    ["both fields malformed", { type: "input_file", filename: 7, file_id: ["file_1"] }],
  ])("renders a generic chip when a file block carries %s", (_case, block) => {
    renderBubble(
      userBubble("still readable", {
        content: [block, { type: "input_text", text: "still readable" }] as MessageContentBlock[],
      }),
    );

    expect(screen.getByText("Attachment")).toBeInTheDocument();
    expect(screen.getByText("still readable")).toBeInTheDocument();
  });

  it("drops a text block whose text is not a string instead of rendering it", () => {
    renderBubble(
      userBubble("real text", {
        content: [
          { type: "input_text", text: { parts: ["oops"] } },
          { type: "input_text", text: "real text" },
        ] as MessageContentBlock[],
      }),
    );

    expect(screen.getByText("real text")).toBeInTheDocument();
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
  });
});

describe("AssistantBubble lifecycle rendering", () => {
  it("shows an interrupted indicator for cancelled assistant bubbles", () => {
    renderBubble(assistantBubble("cancelled"));

    expect(screen.getByTestId("assistant-interrupted-indicator")).toHaveTextContent("Interrupted");
  });

  it("does not show an interrupted indicator for completed assistant bubbles", () => {
    renderBubble(assistantBubble("completed"));

    expect(screen.queryByTestId("assistant-interrupted-indicator")).toBeNull();
  });
});

describe("UserBubble entrance motion", () => {
  it("animates a newly queued composer message as one complete wrapper", () => {
    const [pending] = buildPendingBubbles(
      [{ tempId: "pending_enter", content: [{ type: "input_text", text: "new message" }] }],
      null,
    );

    renderBubble(pending);

    expect(screen.getByTestId("message-bubble")).toHaveClass("animate-user-message-enter");
  });

  it("does not replay the entrance animation for committed history", () => {
    renderBubble(userBubble("existing message"));

    expect(screen.getByTestId("message-bubble")).not.toHaveClass("animate-user-message-enter");
  });
});

describe("UserBubble awaiting-agent marker", () => {
  const content: MessageContentBlock[] = [{ type: "input_text", text: "steer" }];
  const hoverReveal = [
    "md:opacity-0",
    "md:group-hover:opacity-100",
    "md:group-focus-within:opacity-100",
  ];

  it.each([false, true])(
    "dims unread content and reveals an aligned footer on desktop hover or touch (mobile=%s)",
    (mobile) => {
      vi.stubGlobal("matchMedia", () => ({
        matches: mobile,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }));
      const [pending] = buildPendingBubbles(
        [{ tempId: "pend_1", content, sentMidTurn: true }],
        null,
      );
      if (pending.kind !== "user") throw new Error("Expected a pending user bubble");
      renderBubble({ ...pending, createdAtS: 1_762_000_000 });
      const explanation = screen.getByTestId("message-awaiting-agent");
      expect(explanation).toHaveTextContent("The agent will read this after its current step");
      const row = explanation.parentElement;
      const actions = screen.getByTestId("message-timestamp").parentElement;
      expect(explanation.nextElementSibling).toBe(actions);
      expect(actions).not.toContainElement(explanation);
      expect(actions).toContainElement(screen.getByRole("button", { name: "Copy" }));
      expect(row).toHaveClass("items-center", "justify-end", "gap-3", "pt-1");
      expect(row).not.toHaveClass("flex-col");
      for (const element of [explanation, actions]) {
        expect(element).toHaveClass(...(mobile ? ["opacity-100"] : hoverReveal));
        expect(element).not.toHaveClass("opacity-70");
      }
      expect(explanation).toHaveClass("max-w-full", "text-balance", "text-right");
      expect(explanation).not.toHaveClass("truncate");
      expect(explanation).not.toHaveAttribute("tabindex");
      expect(explanation.querySelector("svg")).toBeNull();
      expect(screen.getByTestId("user-message-body")).toHaveClass("opacity-70");
      expect(screen.getByTestId("message-bubble")).not.toHaveClass("opacity-70");
      if (mobile) {
        fireEvent.click(screen.getByTestId("user-message-content"));
        expect(actions).toHaveClass("invisible", "opacity-0");
        expect(explanation).toHaveClass("opacity-100");
        expect(explanation).not.toHaveClass("invisible");
      }
    },
  );

  it.each<MessageContentBlock>([
    { type: "input_file", file_id: "file_1", filename: "notes.txt" },
    { type: "input_image", file_id: "image_1", filename: "photo.png" },
  ])(
    "also dims an attachment-only $type message with a keyboard-accessible explanation",
    async (attachment) => {
      const user = userEvent.setup();
      const [pending] = buildPendingBubbles(
        [
          {
            tempId: "pend_attachment",
            content: [attachment],
            sentMidTurn: true,
          },
        ],
        null,
      );
      if (pending.kind !== "user") throw new Error("Expected a pending user bubble");
      renderBubble({ ...pending, createdAtS: 1_762_000_000 });
      const explanation = screen.getByTestId("message-awaiting-agent");
      const actions = screen.getByTestId("message-timestamp").parentElement;
      expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
      expect(screen.getByTestId("copy-message-link")).toBeDisabled();
      expect(screen.getByTestId("user-message-body")).toHaveClass("opacity-70");
      expect(explanation).toHaveClass(...hoverReveal);
      expect(actions).toHaveClass(...hoverReveal);
      await user.tab({ shift: true });
      expect(explanation).toHaveFocus();
    },
  );

  it("stays hidden for a send that started a turn and for committed history", () => {
    const [pending] = buildPendingBubbles([{ tempId: "pend_2", content }], null);
    if (pending.kind !== "user") throw new Error("Expected a pending user bubble");
    const { rerender } = renderBubble({ ...pending, createdAtS: 1_762_000_000 });
    expect(screen.queryByTestId("message-awaiting-agent")).toBeNull();
    expect(screen.getByTestId("user-message-body")).not.toHaveClass("opacity-70");
    expect(screen.getByTestId("message-timestamp").parentElement).toHaveClass(...hoverReveal);
    // A promoted bubble drops the marker even if a stale flag were carried over.
    rerender(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BubbleView
          bubble={userBubble("steer", { awaitingAgent: true, createdAtS: 1_762_000_000 })}
        />
      </FileViewerContext.Provider>,
    );
    expect(screen.queryByTestId("message-awaiting-agent")).toBeNull();
    expect(screen.getByTestId("user-message-body")).not.toHaveClass("opacity-70");
    expect(screen.getByTestId("message-timestamp").parentElement).toHaveClass(...hoverReveal);
  });

  it("restores full opacity and removes the explanation when the agent reads the message", () => {
    const [pending] = buildPendingBubbles(
      [{ tempId: "pend_read", content, sentMidTurn: true }],
      null,
    );
    const { rerender } = renderBubble(pending);
    expect(screen.getByTestId("user-message-body")).toHaveClass("opacity-70");

    rerender(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BubbleView bubble={userBubble("steer")} />
      </FileViewerContext.Provider>,
    );
    expect(screen.getByTestId("user-message-body")).not.toHaveClass("opacity-70");
    expect(screen.queryByTestId("message-awaiting-agent")).toBeNull();
  });
});

describe("UserBubble copy button", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("uses a compact action button", () => {
    renderBubble(userBubble("copy me please"));

    expect(screen.getByRole("button", { name: "Copy" })).toHaveAttribute("data-size", "icon-xxs");
    expect(screen.getByRole("button", { name: "Copy" })).toHaveClass("max-md:size-8");
  });

  it("copies the message text to the clipboard when clicked", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    renderBubble(userBubble("copy me please"));

    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith("copy me please"));
  });

  it("falls back to execCommand when the async clipboard is unavailable", async () => {
    // The iOS webview / non-secure origins expose no navigator.clipboard, which
    // is exactly where the old direct-writeText guard made this button a silent
    // no-op. copyText() must fall through to the execCommand path instead.
    vi.stubGlobal("navigator", {});
    const realExecCommand = document.execCommand;
    const execCommand = vi.fn().mockReturnValue(true);
    document.execCommand = execCommand;

    try {
      renderBubble(userBubble("copy via fallback"));
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await waitFor(() => expect(execCommand).toHaveBeenCalledWith("copy"));
    } finally {
      document.execCommand = realExecCommand;
    }
  });

  it("shows a toast confirmation on a mobile viewport", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const real = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      matches: /max-width/.test(query),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    })) as typeof window.matchMedia;
    const onToast = vi.fn();
    window.addEventListener("omnigent:toast", onToast);

    try {
      renderBubble(userBubble("copy me please"));
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await waitFor(() => expect(onToast).toHaveBeenCalled());
    } finally {
      window.removeEventListener("omnigent:toast", onToast);
      window.matchMedia = real;
    }
  });

  it("does not render a copy button for an attachments-only message (no text)", () => {
    renderBubble(
      userBubble("", {
        content: [{ type: "input_image", file_id: "f1", filename: "a.png" }],
      }),
    );
    expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
  });
});

describe("UserBubble edit button", () => {
  function renderEditable(bubble: Bubble, { shared = false } = {}) {
    const editMessage = vi.fn<(message: SentMessage) => void>();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <SessionSharedContext.Provider value={shared}>
            <EditSentMessageContext.Provider value={editMessage}>
              {/* A shared session badges other contributors with a tooltip. */}
              <TooltipProvider>
                <BubbleView bubble={bubble} />
              </TooltipProvider>
            </EditSentMessageContext.Provider>
          </SessionSharedContext.Provider>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    return editMessage;
  }

  it("hands only the message's text, mention markers included, to the composer", () => {
    const content: MessageContentBlock[] = [
      { type: "input_file", file_id: "file_1", filename: "notes.pdf" },
      { type: "input_text", text: "summarize this\n\n[Attached: src/app.ts]" },
    ];
    const editMessage = renderEditable(userBubble("", { content, promptItemId: "u1" }));

    fireEvent.click(screen.getByRole("button", { name: "Edit and resend" }));

    // The composer turns the sent mention markers back into tags.
    expect(editMessage).toHaveBeenCalledWith({
      text: "summarize this\n\n[Attached: src/app.ts]",
      // The saved prompt a rewinding composer returns to.
      itemId: "u1",
    });
    // Editing copies the message; the bubble stays in the transcript.
    expect(screen.getByText(/summarize this/)).toBeInTheDocument();
  });

  it("offers no Edit on an attachments-only message, which has no text to copy", () => {
    renderEditable(
      userBubble("", { content: [{ type: "input_image", file_id: "img_1", filename: "a.png" }] }),
    );
    expect(screen.queryByRole("button", { name: "Edit and resend" })).toBeNull();
  });

  it("is absent without a composer to take the message", () => {
    renderBubble(userBubble("hello"));
    expect(screen.queryByRole("button", { name: "Edit and resend" })).toBeNull();
  });

  const pendingSend = (posted: boolean, sentMidTurn = true) =>
    buildPendingBubbles(
      [
        {
          tempId: "pend_mid",
          content: [{ type: "input_text", text: "hello" }],
          ...(sentMidTurn ? { sentMidTurn: true } : {}),
          ...(posted ? { posted: true } : {}),
        },
      ],
      null,
    )[0]!;

  it("is absent until the server accepts the message", () => {
    renderEditable(pendingSend(false, false));
    expect(screen.queryByRole("button", { name: "Edit and resend" })).toBeNull();
    cleanup();
    // Sent mid-turn, but the send request hasn't succeeded yet.
    renderEditable(pendingSend(false));
    expect(screen.getByText("The agent will read this after its current step")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit and resend" })).toBeNull();
  });

  it("offers Edit on a mid-turn message the agent hasn't read yet", () => {
    const onEdit = renderEditable(pendingSend(true));
    expect(screen.getByText("The agent will read this after its current step")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit and resend" }));
    // No saved prompt to rewind to yet, so the composer copies it.
    expect(onEdit).toHaveBeenCalledExactlyOnceWith({ text: "hello" });
  });

  it("hands a shell command over with no prompt to rewind to", () => {
    const onEdit = renderEditable(userBubble("!ls -la", { shellCommand: "ls -la" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit and resend" }));
    expect(onEdit).toHaveBeenCalledExactlyOnceWith({ text: "!ls -la" });
  });

  it("hands a message that is no saved prompt, like a skill echo, over with no prompt", () => {
    const onEdit = renderEditable(userBubble("/simplify", { itemId: "sc_1:user" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit and resend" }));
    expect(onEdit).toHaveBeenCalledExactlyOnceWith({ text: "/simplify" });
  });

  it("offers Edit on an accepted send that started a turn", () => {
    renderEditable(pendingSend(true, false));
    expect(screen.getByRole("button", { name: "Edit and resend" })).toBeInTheDocument();
  });

  describe("with a signed-in viewer", () => {
    beforeEach(() => {
      viewer.id = "me@example.com";
    });
    afterEach(() => {
      viewer.id = null;
    });

    it("is offered on the viewer's own attributed message", () => {
      renderEditable(userBubble("hello", { createdBy: "me@example.com" }), { shared: true });
      expect(screen.getByRole("button", { name: "Edit and resend" })).toBeInTheDocument();
    });

    // Grid panes and sub-agent tabs render without the shared-session context.
    it.each([true, false])(
      "is absent on another contributor's message (session shared: %s)",
      (shared) => {
        renderEditable(userBubble("hello", { createdBy: "teammate@example.com" }), { shared });
        expect(screen.queryByRole("button", { name: "Edit and resend" })).toBeNull();
      },
    );
  });
});

describe("UserBubble copy-link button", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(["pend_12", "server_pending_input_12"])(
    "disables links for pending input %s until promotion, while keeping text copy",
    async (tempId) => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal("navigator", { clipboard: { writeText } });
      vi.stubGlobal("location", { href: "https://app.example/c/conv_1" });
      const [pending] = buildPendingBubbles(
        [{ tempId, content: [{ type: "input_text", text: "queued message" }] }],
        null,
      );
      const { rerender } = renderBubble(pending);
      const link = screen.getByRole("button", { name: "Copy link" });
      expect(link).toBeDisabled();
      fireEvent.click(link);
      expect(writeText).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Copy" }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith("queued message"));

      rerender(
        <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
          <BubbleView bubble={userBubble("queued message", { itemId: "item_42" })} />
        </FileViewerContext.Provider>,
      );
      expect(screen.getByRole("button", { name: "Copy link" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
      await waitFor(() =>
        expect(writeText).toHaveBeenLastCalledWith("https://app.example/c/conv_1?message=item_42"),
      );
    },
  );

  it("copies a ?message= deep link for the bubble itemId", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    vi.stubGlobal("location", {
      href: "https://app.example/c/conv_1?debug=1",
    });

    renderBubble(userBubble("link me", { itemId: "item_42" }));
    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));

    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        "https://app.example/c/conv_1?debug=1&message=item_42",
      ),
    );
    expect(screen.getByTestId("message-bubble")).toHaveAttribute("data-message-id", "item_42");
  });
});

describe("AssistantBubble copy-link button", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("stamps data-message-id with the responseId and copies that link", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    vi.stubGlobal("location", {
      href: "https://app.example/c/conv_1",
    });

    renderBubble(assistantBubble("completed"));
    expect(screen.getByTestId("message-bubble")).toHaveAttribute(
      "data-message-id",
      "codex_turn_123",
    );
    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith("https://app.example/c/conv_1?message=codex_turn_123"),
    );
  });
});

function pills() {
  return screen.queryAllByTestId("mention-pill").map((pill) => pill.textContent);
}

describe("UserBubble @-mention pills", () => {
  it("renders file and folder markers as pills where they sit in the sentence", () => {
    renderBubble(userBubble("summarize [Attached: src/server.ts] and [Attached: docs/] please"));

    // The marker paths render as pills (folder keeps its trailing slash) inline...
    expect(pills()).toEqual(["@src/server.ts", "@docs/"]);
    expect(screen.getAllByTestId("mention-pill")[0].closest("p")?.textContent).toBe(
      "summarize @src/server.ts and @docs/ please",
    );
    // ...while the raw "[Attached: …]" marker text never shows.
    expect(screen.queryByText(/\[Attached:/)).toBeNull();
  });

  it("renders pills for the codex 'Attached file:' wording too", () => {
    renderBubble(userBubble("[Attached file: src/a.ts]\n\ncheck this"));
    expect(pills()).toEqual(["@src/a.ts"]);
    expect(screen.queryByText(/\[Attached/)).toBeNull();
  });

  it("keeps the line span of a partial-file attach in its pill", () => {
    renderBubble(userBubble("review [Attached: bob-max-gain/docker-compose.yml:2-9]"));
    expect(pills()).toEqual(["@bob-max-gain/docker-compose.yml:2-9"]);
    // A long path can truncate the label; the hover title keeps the full span.
    const longPath = `${"deeply/nested/".repeat(8)}service/docker-compose.yml`;
    cleanup();
    renderBubble(userBubble(`review [Attached: ${longPath}:120-188]`));
    expect(screen.getByTestId("mention-pill")).toHaveAttribute("title", `${longPath}:120-188`);
  });

  // An explicit upload is materialized to disk by the native executor, which
  // injects an *absolute* "[Attached: <bridge>/uploads/…]" marker for the CLI.
  // The upload already rides in as an input_image / input_file block, so the
  // marker must NOT also surface as a path chip (it would double-render, and
  // the path is an internal temp dir).
  it("does not pill an absolute upload marker (already shown via its file block)", () => {
    renderBubble(
      userBubble(
        "[Attached: /var/folders/x/omnigent-1/claude-native/abc/uploads/image.png]\n\nwhat is this",
      ),
    );
    // No "@…" pill for the absolute upload path.
    expect(screen.queryByText(/^@\//)).toBeNull();
    expect(screen.queryByText(/uploads\/image\.png/)).toBeNull();
    // The marker is still stripped from the body and the prose survives.
    expect(screen.queryByText(/\[Attached:/)).toBeNull();
    expect(screen.getByText("what is this")).toBeInTheDocument();
  });

  // The absolute-path heuristic is OS-agnostic so it still suppresses the
  // chip if an executor ever materializes an upload on a Windows host
  // (drive-letter or UNC root), where the marker wouldn't start with "/".
  it.each([
    ["C:\\Users\\me\\AppData\\Local\\Temp\\omnigent\\uploads\\image.png", "drive (backslash)"],
    ["C:/Users/me/AppData/Local/Temp/omnigent/uploads/image.png", "drive (forward slash)"],
    ["\\\\host\\share\\omnigent\\uploads\\image.png", "UNC"],
  ])("does not pill a Windows-style absolute upload marker (%s)", (path) => {
    renderBubble(userBubble(`[Attached: ${path}]\n\nwhat is this`));
    expect(screen.queryByText(/uploads/)).toBeNull();
    expect(screen.getByText("what is this")).toBeInTheDocument();
  });

  it("pills a relative @-mention but not an absolute upload in the same message", () => {
    renderBubble(
      userBubble(
        "[Attached: /tmp/omnigent/claude-native/abc/uploads/image.png]\n" +
          "[Attached: src/server.ts]\n\ncompare",
      ),
    );
    // Workspace @-mention still renders as a pill...
    expect(pills()).toEqual(["@src/server.ts"]);
    // ...the materialized upload does not.
    expect(screen.queryByText(/uploads\/image\.png/)).toBeNull();
  });
});

describe("UserBubble still-sending note", () => {
  const content: MessageContentBlock[] = [{ type: "input_text", text: "ship it" }];

  it("shows on a send whose POST is unanswered and clears once it is posted", () => {
    const [unanswered] = buildPendingBubbles(
      [{ tempId: "pend_slow", content, stillSending: true }],
      null,
    );
    const { rerender } = renderBubble(unanswered!);
    expect(screen.getByTestId("message-still-sending")).toHaveTextContent("Still sending…");

    const [posted] = buildPendingBubbles(
      [{ tempId: "pend_slow", content, stillSending: true, posted: true }],
      null,
    );
    rerender(
      <FileViewerContext.Provider value={FILE_VIEWER_NOOP}>
        <BubbleView bubble={posted!} />
      </FileViewerContext.Provider>,
    );
    expect(screen.queryByTestId("message-still-sending")).toBeNull();
  });
});

describe("UserBubble rate-limited note", () => {
  const queued = (overrides: Partial<QueuedMessage> = {}): QueuedMessage => ({
    queueId: "q_1",
    text: "ship it",
    conversationId: "conv_x",
    ...overrides,
  });
  const actions = () => ({ retry: vi.fn(), remove: vi.fn() });

  it("keeps a refused send in the transcript, counting down to its resend", () => {
    vi.useFakeTimers({ now: 1_000_000 });
    try {
      const [bubble] = buildRateLimitedBubbles(
        [queued({ rateLimit: { retries: 1, since: 1_000_000, resendAt: 1_002_500, order: 1 } })],
        null,
        actions(),
      );
      renderBubble(bubble!);
      expect(screen.getByText("ship it")).toBeInTheDocument();
      const note = screen.getByTestId("message-rate-limited");
      expect(note).toHaveTextContent("Rate limited, retrying in 3s");
      // While it waits it can be dropped, but there's nothing to retry yet.
      expect(screen.getByRole("button", { name: "Remove this unsent message" })).toBeEnabled();
      expect(screen.queryByRole("button", { name: "Retry sending this message" })).toBeNull();
      act(() => vi.advanceTimersByTime(1_000));
      expect(note).toHaveTextContent("Rate limited, retrying in 2s");
      act(() => vi.advanceTimersByTime(2_000));
      expect(note).toHaveTextContent("Rate limited, sending…");
    } finally {
      vi.useRealTimers();
    }
  });

  it("offers Retry and Remove, calmly, once a send ran out of tries", () => {
    const handlers = actions();
    const [bubble] = buildRateLimitedBubbles(
      [
        queued({
          requiresRetry: true,
          rateLimit: { retries: 4, since: 1, resendAt: null, order: 1 },
        }),
      ],
      null,
      handlers,
    );
    renderBubble(bubble!);
    const note = screen.getByTestId("message-rate-limited");
    expect(note).toHaveTextContent("Rate limited: not sent.");
    expect(note).not.toHaveClass("text-destructive");
    fireEvent.click(screen.getByRole("button", { name: "Retry sending this message" }));
    expect(handlers.retry).toHaveBeenCalledWith("q_1");
    fireEvent.click(screen.getByRole("button", { name: "Remove this unsent message" }));
    expect(handlers.remove).toHaveBeenCalledWith("q_1");
  });

  it("reads as a failure when a resend failed for another reason", () => {
    const [bubble] = buildRateLimitedBubbles(
      [
        queued({
          requiresRetry: true,
          rateLimit: { retries: 1, since: 1, resendAt: null, order: 1, failed: true },
        }),
      ],
      null,
      actions(),
    );
    renderBubble(bubble!);
    const note = screen.getByTestId("message-rate-limited");
    expect(note).toHaveTextContent("Not sent.");
    expect(note).toHaveClass("text-destructive");
  });

  it("shows a send held behind a refused one as sending", () => {
    const bubbles = buildRateLimitedBubbles(
      [
        queued({
          queueId: "q_a",
          rateLimit: { retries: 1, since: 1, resendAt: Date.now() + 5_000, order: 1 },
        }),
        queued({
          queueId: "q_b",
          text: "after it",
          rateLimit: { retries: 0, resendAt: null, order: 2 },
        }),
      ],
      null,
      actions(),
    );
    expect(bubbles).toHaveLength(2);
    renderBubble(bubbles[1]!);
    expect(screen.getByTestId("message-rate-limited")).toHaveTextContent("Sending…");
    expect(screen.getByTestId("message-rate-limited")).not.toHaveTextContent("Rate limited");
  });

  it("leaves a send that was held behind a refused one to the queue once that one went", () => {
    const held = queued({ rateLimit: { retries: 0, resendAt: null, order: 2 } });
    expect(buildRateLimitedBubbles([held], null, actions())).toEqual([]);
  });

  it("leaves a message queued behind a running turn to the composer's queue", () => {
    expect(buildRateLimitedBubbles([queued()], null, actions())).toEqual([]);
  });
});

const SCOPED_FILE_VIEWER = { ...FILE_VIEWER_NOOP, conversationId: "conv_cmd" };

describe("UserBubble command tint", () => {
  function PublishCommands({
    commands = PUBLISHED_COMMANDS,
    nativeShell = null,
  }: {
    commands?: string[];
    nativeShell?: string | null;
  }) {
    usePublishComposerCommands("conv_cmd", commands, nativeShell);
    return null;
  }
  const PUBLISHED_COMMANDS = ["/team"];
  const TINTED_TEAM = '<span class="text-brand-accent">/team</span>';
  let queryClient: QueryClient;

  beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // Bubbles may ask for session info; keep it pending instead of hitting the network.
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
  });
  afterEach(() => {
    queryClient.clear();
    vi.unstubAllGlobals();
  });

  function scopedTree(bubble: Bubble, publish: ReactNode) {
    return (
      <QueryClientProvider client={queryClient}>
        <ConversationScopeContext.Provider value="conv_cmd">
          {publish}
          <FileViewerContext.Provider value={SCOPED_FILE_VIEWER}>
            <BubbleView bubble={bubble} />
          </FileViewerContext.Provider>
        </ConversationScopeContext.Provider>
      </QueryClientProvider>
    );
  }
  function renderScoped(bubble: Bubble, publish: ReactNode) {
    return render(scopedTree(bubble, publish));
  }

  it("tints a known command the composer published, keeping the args in its paragraph", () => {
    renderScoped(userBubble("/team fix **the** bug"), <PublishCommands />);
    const token = screen.getByText("/team");
    expect(token).toHaveClass("text-brand-accent");
    expect(token.closest("p")).toHaveTextContent("/team fix the bug");
  });

  it("tints the command and links a PR reference in the same paragraph", () => {
    queryClient.setQueryData(["github-info", "conv_cmd"], {
      object: "session.github.info",
      available: true,
      repo: { name_with_owner: "acme/app", host: "github.com" },
      workspace_repo: { name_with_owner: "acme/app", host: "github.com" },
      prs: [{ url: "https://github.com/acme/app/pull/4242", host: "github.com", number: 4242 }],
    });
    renderScoped(userBubble("/team review #4242"), <PublishCommands />);
    expect(screen.getByText("/team")).toHaveClass("text-brand-accent");
    expect(screen.getByRole("link", { name: /#4242/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/4242",
    );
  });

  it("tints the command and pills a tagged file in the same paragraph", () => {
    renderScoped(userBubble("/team review [Attached: src/a.ts] now"), <PublishCommands />);
    const token = screen.getByText("/team");
    expect(token).toHaveClass("text-brand-accent");
    expect(pills()).toEqual(["@src/a.ts"]);
    expect(token.closest("p")).toHaveTextContent("/team review @src/a.ts now");
  });

  it.each([
    ["a reply quote", userBubble("/team fix it\n\n> the quoted line")],
    [
      "a file",
      userBubble("", {
        content: [
          { type: "input_text", text: "/team fix it" },
          { type: "input_file", file_id: "file_1", filename: "notes.txt" },
        ],
      }),
    ],
    [
      "an image",
      userBubble("", {
        content: [
          { type: "input_text", text: "/team fix it" },
          { type: "input_image", file_id: "file_2", filename: "shot.png" },
        ],
      }),
    ],
  ])(
    "leaves a command untinted when the send carries %s, as the composer does",
    (_label, bubble) => {
      renderScoped(bubble, <PublishCommands />);
      expect(screen.getByTestId("user-message-content")).toHaveTextContent("/team fix it");
      expect(document.querySelector(".text-brand-accent")).toBeNull();
    },
  );

  // A known limit: Markdown makes a four-space indent a code block, so the token never leads a
  // paragraph and stays plain, while the text renders unchanged.
  it("leaves an indented command untinted and its text unchanged", () => {
    renderScoped(userBubble("    /team fix it"), <PublishCommands />);
    expect(screen.getByTestId("user-message-content")).toHaveTextContent("/team fix it");
    expect(document.querySelector(".text-brand-accent")).toBeNull();
  });

  it("follows the catalog as it is replaced and removed under an existing bubble", () => {
    const bubble = userBubble("/team fix it");
    const view = renderScoped(bubble, <PublishCommands />);
    const tinted = () => screen.queryByText("/team", { selector: ".text-brand-accent" });
    const text = () => screen.getByTestId("user-message-content").textContent;
    expect(tinted()).not.toBeNull();

    const rerender = (publish: ReactNode) => view.rerender(scopedTree(bubble, publish));
    rerender(<PublishCommands commands={["/help"]} />);
    expect(tinted()).toBeNull();
    expect(text()).toBe("/team fix it");

    rerender(<PublishCommands commands={["/help", "/team"]} />);
    expect(tinted()).not.toBeNull();

    rerender(null);
    expect(tinted()).toBeNull();
    expect(text()).toBe("/team fix it");
  });

  it("adds no trailing space after a command sent without args", () => {
    renderScoped(userBubble("/team"), <PublishCommands />);
    expect(screen.getByText("/team")).toHaveClass("text-brand-accent");
    expect(screen.getByTestId("user-message-content").textContent).toBe("/team");
  });

  it.each([
    ["a skill", "$review fix it", "$review"],
    ["leading whitespace", "  /team fix it", "/team"],
  ])("tints a command after %s", (_label, text, token) => {
    renderScoped(userBubble(text), <PublishCommands commands={["/team", "$review"]} />);
    expect(screen.getByText(token)).toHaveClass("text-brand-accent");
    expect(screen.getByTestId("message-bubble")).toHaveTextContent(text.trim());
  });

  // The parse-equivalence matrix lives with FilePathAwareMessageResponse; this one goes through
  // the bubble, whose raw HTML renders as text.
  it("renders a tinted command with raw HTML args like the untinted text", () => {
    const text = "/team <details>more</details>";
    const plain = renderScoped(userBubble(text), null);
    const untinted = screen.getByTestId("user-message-content").innerHTML;
    plain.unmount();

    renderScoped(userBubble(text), <PublishCommands />);
    const tinted = screen.getByTestId("user-message-content").innerHTML;
    expect(tinted).toContain(TINTED_TEAM);
    expect(tinted.replace(TINTED_TEAM, "/team")).toBe(untinted);
    expect(screen.getByTestId("message-bubble")).toHaveTextContent(text);
  });

  it.each([
    ["an unknown command", "/typo fix it", "/typo", <PublishCommands key="p" />],
    ["no published commands", "/team fix it", "/team", null],
  ])("leaves %s untinted", (_label, text, token, publish) => {
    renderScoped(userBubble(text), publish);
    expect(screen.queryByText(token)).toBeNull();
    expect(screen.getByTestId("message-bubble")).toHaveTextContent(text);
  });

  it("renders a pending `!cmd` literally only when the session runs native shell input", () => {
    const bubble = userBubble("!echo **hi**", { pending: true });
    const view = renderScoped(bubble, <PublishCommands nativeShell="codex-native" />);
    expect(screen.getByText("!echo **hi**").tagName).toBe("CODE");
    view.unmount();

    renderScoped(bubble, <PublishCommands />);
    expect(screen.queryByText("!echo **hi**")).toBeNull();
    const rendered = screen.getByTestId("message-bubble");
    expect(within(rendered).getByText("hi")).toHaveAttribute("data-streamdown", "strong");
    expect(rendered.querySelector("pre")).toBeNull();
    expect(rendered).toHaveTextContent("!echo hi");
  });

  it("classifies a pending peer message by its raw text, keeping the sender", () => {
    renderScoped(
      userBubble("[Message from session s_source]\n!echo **hi**", { pending: true }),
      <PublishCommands nativeShell="codex-native" />,
    );
    expect(screen.getByTestId("collapsed-session-message")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("expand-session-message"));
    const bubble = screen.getByTestId("message-bubble");
    expect(within(bubble).getByTestId("message-origin")).toBeInTheDocument();
    expect(bubble.querySelector("pre")).toBeNull();
    expect(within(bubble).getByText("hi")).toHaveAttribute("data-streamdown", "strong");
  });

  it("does not tint a known command in another session's message", () => {
    renderScoped(userBubble("[Message from session s_source]\n/team fix it"), <PublishCommands />);
    fireEvent.click(screen.getByTestId("expand-session-message"));
    const bubble = screen.getByTestId("message-bubble");
    expect(within(bubble).getByTestId("message-origin")).toBeInTheDocument();
    expect(bubble).toHaveTextContent("/team fix it");
    expect(bubble.querySelector(".text-brand-accent")).toBeNull();
  });

  it.each([
    ["a committed bubble", userBubble("!echo **hi**")],
    [
      "a multi-block bubble",
      userBubble("", {
        pending: true,
        content: [
          { type: "input_text", text: "!echo " },
          { type: "input_text", text: "**hi**" },
        ],
      }),
    ],
  ])("renders `!cmd` as markdown for %s", (_label, bubble) => {
    renderScoped(bubble, <PublishCommands nativeShell="codex-native" />);
    expect(screen.queryByText("!echo **hi**")).toBeNull();
    expect(screen.getByTestId("message-bubble")).toHaveTextContent("!echo hi");
  });
});
