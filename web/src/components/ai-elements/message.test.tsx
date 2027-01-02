import userEvent from "@testing-library/user-event";
import type { Element as HastElement, Root as HastRoot } from "hast";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AskUserQuestionForm } from "@/components/blocks/AskUserQuestionForm";
import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import type { AnyBlock } from "@/lib/blocks";
import { CODE_BLOCK_WORD_WRAP_STORAGE_KEY, readCodeBlockWordWrap } from "@/lib/codeWrapPreferences";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { setEmbedRoot } from "@/lib/host";
import { useChatStore } from "@/store/chatStore";
import { MermaidPreview } from "@/shell/MermaidPreview";
import { ShellCommandContext } from "@/shell/ShellCommandContext";
import { Reasoning, ReasoningContent } from "./reasoning";
import {
  hasOpenCodeFence,
  Message,
  MessageAction,
  MessageActions,
  MessageResponse,
} from "./message";

const clipboardDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, "clipboard");
const execCommandDescriptor = Object.getOwnPropertyDescriptor(Document.prototype, "execCommand");

afterEach(() => {
  localStorage.removeItem(CODE_BLOCK_WORD_WRAP_STORAGE_KEY);
  setEmbedRoot(null);
  vi.unstubAllGlobals();
  cleanup();
  vi.restoreAllMocks();
  if (clipboardDescriptor) {
    Object.defineProperty(Navigator.prototype, "clipboard", clipboardDescriptor);
  } else {
    delete (Navigator.prototype as { clipboard?: unknown }).clipboard;
  }

  if (execCommandDescriptor) {
    Object.defineProperty(Document.prototype, "execCommand", execCommandDescriptor);
  } else {
    delete (Document.prototype as { execCommand?: unknown }).execCommand;
  }
});

describe("Message", () => {
  it("keeps the message shrinkable", () => {
    render(<Message data-testid="message" from="assistant" />);

    expect(screen.getByTestId("message")).toHaveClass("min-w-0");
  });

  it("keeps a caller's width override alongside min-w-0", () => {
    render(<Message className="max-w-3xl" data-testid="message" from="assistant" />);

    const message = screen.getByTestId("message");
    expect(message).toHaveClass("min-w-0", "max-w-3xl");
  });
});

// Streamdown renders a diagram only once an IntersectionObserver reports it
// visible; report every observed element visible so diagrams render in jsdom.
class VisibleIntersectionObserver {
  private readonly callback: IntersectionObserverCallback;
  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback;
  }
  observe(target: Element) {
    this.callback(
      [{ isIntersecting: true, target } as IntersectionObserverEntry],
      this as unknown as IntersectionObserver,
    );
  }
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] {
    return [];
  }
}

describe("MessageResponse", () => {
  it("blocks external image markdown and renders a placeholder", async () => {
    render(<MessageResponse>{"![leak](https://attacker.example/pixel.png)"}</MessageResponse>);

    expect(document.querySelector('img[src^="https://attacker.example"]')).toBeNull();
    expect(await screen.findByText("[Image blocked: leak]")).toBeTruthy();
  });

  describe("rehypePluginsAfterSanitizing", () => {
    // Puts a remote image where the text says IMAGE, which hardening would otherwise block.
    const addImage = () => (tree: HastRoot) => {
      const replace = (parent: HastRoot | HastElement) => {
        parent.children = parent.children.map((child) =>
          child.type === "text" && child.value === "IMAGE"
            ? {
                type: "element",
                tagName: "img",
                properties: { src: "https://example.com/added.png", alt: "added" },
                children: [],
              }
            : child,
        ) as typeof parent.children;
        for (const child of parent.children) if (child.type === "element") replace(child);
      };
      replace(tree);
    };
    const PLUGINS = [addImage];

    it("runs the caller's plugins once sanitizing and hardening are done", async () => {
      render(<MessageResponse rehypePluginsAfterSanitizing={PLUGINS}>IMAGE</MessageResponse>);
      expect(await screen.findByRole("img", { name: "added" })).toHaveAttribute(
        "src",
        "https://example.com/added.png",
      );
    });

    // Without the prop, "blocks external image markdown and renders a placeholder" covers this.
    it("keeps blocking external images with an empty list", async () => {
      render(
        <MessageResponse rehypePluginsAfterSanitizing={[]}>
          {"![leak](https://attacker.example/pixel.png) IMAGE"}
        </MessageResponse>,
      );
      expect(await screen.findByText("[Image blocked: leak]")).toBeTruthy();
      expect(screen.queryByRole("img")).toBeNull();
    });
  });

  describe("allowGitHubAttachmentImages", () => {
    const asset = "https://github.com/user-attachments/assets/381e47c8-e3f1-4c3e-9b3d-aac5cfb3557b";

    it("shows GitHub attachment images without a referrer", async () => {
      render(<MessageResponse allowGitHubAttachmentImages>{`![shot](${asset})`}</MessageResponse>);

      const image = await screen.findByRole("img", { name: "shot" });
      expect(image).toHaveAttribute("src", asset);
      expect(image).toHaveAttribute("referrerpolicy", "no-referrer");
    });

    it.each([
      ["another host", "https://attacker.example/pixel.png?q=secret"],
      ["a path escaping the assets", "https://github.com/user-attachments/assets/../../x/y.png"],
      ["a query string", `${asset}?q=secret`],
      ["another GitHub path", "https://github.com/attacker/repo/raw/main/pixel.png"],
      ["plain http", asset.replace("https:", "http:")],
      ["a fragment", `${asset}#x`],
      ["a trailing slash", `${asset}/`],
      ["a lookalike host", asset.replace("github.com", "github.com.evil.example")],
      ["userinfo", asset.replace("https://", "https://github.com@evil.example/")],
      ["an id that isn't a UUID", "https://github.com/user-attachments/assets/deadbeef"],
    ])("still blocks %s", async (_case, url) => {
      render(<MessageResponse allowGitHubAttachmentImages>{`![leak](${url})`}</MessageResponse>);

      expect(await screen.findByText("[Image blocked: leak]")).toBeTruthy();
      expect(document.querySelector("img")).toBeNull();
    });

    it("drops every other attribute a raw-HTML GitHub image carries", async () => {
      render(
        <MessageResponse allowGitHubAttachmentImages>
          {`<img src="${asset}" alt="shot" srcset="https://evil.example/x.png 1x">`}
        </MessageResponse>,
      );

      const image = await screen.findByRole("img", { name: "shot" });
      expect(image).toHaveAttribute("src", asset);
      expect(image).not.toHaveAttribute("srcset");
    });

    it("doesn't treat a raw parked-image tag as a GitHub image", async () => {
      render(
        <MessageResponse allowGitHubAttachmentImages>
          {
            'before <omnigent-github-image src="https://evil.example/x.png"></omnigent-github-image>'
          }
        </MessageResponse>,
      );

      await screen.findByText(/before/);
      expect(document.querySelector("img")).toBeNull();
    });

    it("leaves GitHub attachment images blocked without the option", async () => {
      render(<MessageResponse>{`![shot](${asset})`}</MessageResponse>);

      expect(await screen.findByText("[Image blocked: shot]")).toBeTruthy();
    });

    it.each([
      ["its own paragraph", `Demo:\n\n${asset}\n\nAfter`],
      ["its own line", `Demo:\n${asset}\nAfter`],
    ])("plays a bare GitHub attachment URL on %s as a video", async (_case, markdown) => {
      render(<MessageResponse allowGitHubAttachmentImages>{markdown}</MessageResponse>);

      await screen.findByText(/Demo:/);
      const video = document.querySelector("video");
      expect(video).toHaveAttribute("src", asset);
      expect(video).toHaveAttribute("controls");
      expect(video).toHaveAttribute("preload", "metadata");
      expect(screen.queryByRole("link")).toBeNull();
    });

    it.each([
      ["a titled link", `[clip](${asset})`],
      ["a URL inside a sentence", `See ${asset} for the clip`],
      ["another host", "https://attacker.example/clip.mp4"],
      ["a query string", `${asset}?q=secret`],
    ])("leaves %s a link", async (_case, markdown) => {
      render(<MessageResponse allowGitHubAttachmentImages>{markdown}</MessageResponse>);

      expect(await screen.findByRole("link")).toBeTruthy();
      expect(document.querySelector("video")).toBeNull();
    });

    it("doesn't treat a raw parked-video tag as a GitHub video", async () => {
      render(
        <MessageResponse allowGitHubAttachmentImages>
          {
            'before <omnigent-github-video src="https://evil.example/x.mp4"></omnigent-github-video>'
          }
        </MessageResponse>,
      );

      await screen.findByText(/before/);
      expect(document.querySelector("video")).toBeNull();
    });

    it("leaves a bare GitHub attachment URL a link without the option", async () => {
      render(<MessageResponse>{asset}</MessageResponse>);

      expect(await screen.findByRole("link", { name: asset })).toHaveAttribute("href", asset);
      expect(document.querySelector("video")).toBeNull();
    });

    it("leaves links as the default renderer treats them", async () => {
      render(
        <MessageResponse allowGitHubAttachmentImages>
          {"[docs](docs/x.md) [root](/README.md)"}
        </MessageResponse>,
      );

      expect(await screen.findByText(/\[blocked\]/)).toHaveTextContent("docs [blocked]");
      expect(screen.getByRole("link", { name: "root" })).toHaveAttribute("href", "/README.md");
    });
  });

  describe("Omnigent session deep links", () => {
    const sessionLink = "omnigent://127.0.0.1:53694/c/e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9";

    it.each([
      ["a markdown link", `[the worker chat](${sessionLink})`, "the worker chat"],
      ["an autolink", `<${sessionLink}>`, sessionLink],
      ["a raw HTML anchor", `<a href="${sessionLink}">worker</a>`, "worker"],
    ])("keeps %s clickable", async (_case, markdown, name) => {
      render(<MessageResponse>{markdown}</MessageResponse>);

      const link = await screen.findByRole("link", { name });
      expect(link).toHaveAttribute("href", sessionLink);
      expect(screen.queryByText(/\[blocked\]/)).toBeNull();
    });

    it("keeps a session link clickable among file links", async () => {
      render(<MessageResponse markFileLinks>{`[worker](${sessionLink})`}</MessageResponse>);

      expect(await screen.findByRole("link", { name: "worker" })).toHaveAttribute(
        "href",
        sessionLink,
      );
    });

    it.each([
      ["another custom scheme", "vscode://file/tmp/x.py"],
      ["another Omnigent path", "omnigent://127.0.0.1:53694/settings"],
      ["the server root", "omnigent://127.0.0.1:53694/"],
      ["a nested chat path", "omnigent://127.0.0.1:53694/c/abc/files"],
      ["a query string", `${sessionLink}?desktop_ack=1:${"a".repeat(64)}`],
      ["an empty query", `${sessionLink}?`],
      ["a fragment", `${sessionLink}#x`],
      ["credentials", "omnigent://user:secret@127.0.0.1:53694/c/abc"],
      ["no host", "omnigent:///c/abc"],
      ["a malformed host", "omnigent://%/c/abc"],
      ["an out-of-range port", "omnigent://127.0.0.1:99999/c/abc"],
      ["an encoded id", "omnigent://127.0.0.1:53694/c/a%2Fb"],
      ["a dot segment", "omnigent://127.0.0.1:53694/settings/../c/abc"],
      ["an encoded dot segment", "omnigent://127.0.0.1:53694/x/%2e%2e/c/abc"],
      ["an uppercase scheme", sessionLink.replace("omnigent", "OMNIGENT")],
    ])("still blocks %s", async (_case, href) => {
      render(<MessageResponse>{`[target](${href})`}</MessageResponse>);

      expect(await screen.findByText(/\[blocked\]/)).toHaveTextContent("target [blocked]");
      expect(screen.queryByRole("link", { name: "target" })).toBeNull();
    });
  });

  it("re-renders when rendering props change even if the text is unchanged", async () => {
    const { container, rerender } = render(
      <MessageResponse className="math-config-a">same text</MessageResponse>,
    );

    expect(container.firstElementChild).toHaveClass("math-config-a");

    rerender(<MessageResponse className="math-config-b">same text</MessageResponse>);

    await waitFor(() => {
      expect(container.firstElementChild).toHaveClass("math-config-b");
    });
  });

  // Each edit keeps the source positions of every Markdown element it touches.
  it.each([
    ["a paragraph", "Ran on abc1234 today.", "Ran on def5678 today.", "abc1234", "def5678"],
    [
      "a table cell",
      "| Case | Pass |\n| --- | --- |\n| alerts | 72/75 |\n| pages | 20/20 |",
      "| Case | Pass |\n| --- | --- |\n| alerts | 74/75 |\n| pages | 20/20 |",
      "72/75",
      "74/75",
    ],
    [
      "a list item",
      "- ran on abc1234\n- last item",
      "- ran on def5678\n- last item",
      "abc1234",
      "def5678",
    ],
    ["a code block", "```\nrun abc1234\n```", "```\nrun def5678\n```", "abc1234", "def5678"],
  ])("renders the new text of %s edited in place", async (_case, before, after, stale, fresh) => {
    const { container, rerender } = render(<MessageResponse>{before}</MessageResponse>);
    await waitFor(() => expect(container).toHaveTextContent(stale));

    rerender(<MessageResponse>{after}</MessageResponse>);

    await waitFor(() => expect(container).toHaveTextContent(fresh));
    await act(async () => {});
    expect(container).not.toHaveTextContent(stale);
  });

  it("renders the new start line of a code fence whose metadata is edited in place", async () => {
    const { container, rerender } = render(
      <MessageResponse>{"```js startLine=10\nrun abc1234\n```"}</MessageResponse>,
    );
    await waitFor(() =>
      expect(container.querySelector("code")).toHaveStyle("counter-reset: line 9"),
    );

    rerender(<MessageResponse>{"```js startLine=20\nrun abc1234\n```"}</MessageResponse>);

    await waitFor(() =>
      expect(container.querySelector("code")).toHaveStyle("counter-reset: line 19"),
    );
  });

  it("explains an invalid mermaid fence instead of dumping the parser error", async () => {
    vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
    render(
      <MessageResponse>
        {
          "```mermaid\nsequenceDiagram\n    A->>B: hi\n    Note over A,B: once; twice\n    A=>B: again\n```"
        }
      </MessageResponse>,
    );

    const card = await screen.findByTestId("mermaid-error", {}, { timeout: 10_000 });
    expect(card.textContent).toContain("Mermaid couldn't parse line 3");
    expect(card.querySelector("code")?.textContent).toBe("Note over A,B: once; twice");
    expect(card.textContent).toContain("#59;");
  }, 15_000);

  it("gives prose a break opportunity for an unbroken run (OMNI-2900)", () => {
    const { container } = render(<MessageResponse>same text</MessageResponse>);

    expect(container.firstElementChild).toHaveClass("wrap-anywhere");
  });

  it("closes unfinished emphasis only while the text streams", () => {
    const { container, rerender } = render(
      <MessageResponse isStreaming>{"Some **bold"}</MessageResponse>,
    );
    expect(container.querySelector("[data-streamdown=strong]")?.textContent).toBe("bold");

    // The reply settles with the text its last delta already showed.
    const text = 'The stray "__" mark.\n\nLast line.';
    rerender(<MessageResponse isStreaming>{text}</MessageResponse>);
    rerender(<MessageResponse>{text}</MessageResponse>);
    expect(container.textContent).toMatch(/Last line\.$/);
  });

  it("keeps wrap-anywhere alongside a caller-supplied className", () => {
    const { container } = render(
      <MessageResponse className="math-config-a">same text</MessageResponse>,
    );

    expect(container.firstElementChild).toHaveClass("wrap-anywhere", "math-config-a");
  });
});

describe.each([true, false])("Mermaid fullscreen (embedded=%s)", (embedded) => {
  const source = "flowchart LR\n  Alpha --> Beta";
  const markdown = `\`\`\`mermaid\n${source}\n\`\`\``;

  it.each([
    ["chat", () => <MessageResponse>{markdown}</MessageResponse>],
    ["preview/editor", () => <MermaidPreview source={source} />],
    [
      "reasoning",
      () => (
        <Reasoning open>
          <ReasoningContent>{markdown}</ReasoningContent>
        </Reasoning>
      ),
    ],
  ])(
    "opens and dismisses the diagram from %s",
    async (_surface, content) => {
      vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
      // jsdom has no SVG layout; keep the real Mermaid renderer and supply its measurements.
      const originalGetBBox = Object.getOwnPropertyDescriptor(SVGElement.prototype, "getBBox");
      Object.defineProperty(SVGElement.prototype, "getBBox", {
        configurable: true,
        value: () => ({ x: 0, y: 0, width: 100, height: 40 }),
      });
      const root = document.createElement("div");
      root.className = "omnigent-app";
      document.body.appendChild(root);
      setEmbedRoot(embedded ? root : null);
      try {
        const { container } = render(content(), { container: root });
        await waitFor(
          () => {
            expect(container.querySelector('svg[id^="mermaid-"]')).not.toBeNull();
          },
          { timeout: 10_000 },
        );
        const svg = container.querySelector('svg[id^="mermaid-"]')!;
        expect(svg.textContent).toContain("Alpha");
        expect(screen.getAllByTitle("View fullscreen")).toHaveLength(1);
        fireEvent.click(screen.getByTitle("View fullscreen"));
        const exit = screen.getByTitle("Exit fullscreen");
        const overlay = exit.parentElement!;
        expect(overlay.parentElement).toBe(embedded ? root : document.body);
        expect(overlay.querySelector('svg[id^="mermaid-"]')?.outerHTML).toBe(svg.outerHTML);
        expect(document.documentElement).toHaveAttribute("data-fullscreen-overlay-open");
        fireEvent.click(exit);
        expect(screen.queryByTitle("Exit fullscreen")).toBeNull();
        expect(document.documentElement).not.toHaveAttribute("data-fullscreen-overlay-open");
        fireEvent.click(screen.getByTitle("View fullscreen"));
        fireEvent.keyDown(window, { key: "Escape" });
        expect(screen.queryByTitle("Exit fullscreen")).toBeNull();
      } finally {
        cleanup();
        root.remove();
        if (originalGetBBox)
          Object.defineProperty(SVGElement.prototype, "getBBox", originalGetBBox);
        else delete (SVGElement.prototype as { getBBox?: unknown }).getBBox;
      }
    },
    15_000,
  );
});

describe("a streaming Mermaid fence", () => {
  const open = "Flow:\n\n```mermaid\nflowchart LR\n  Alpha --> Beta\n";
  const closed = `${open}\`\`\`\n\nDone.`;
  const originalGetBBox = Object.getOwnPropertyDescriptor(SVGElement.prototype, "getBBox");

  beforeEach(() => {
    vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
    // jsdom has no SVG layout; keep the real Mermaid renderer and supply its measurements.
    Object.defineProperty(SVGElement.prototype, "getBBox", {
      configurable: true,
      value: () => ({ x: 0, y: 0, width: 100, height: 40 }),
    });
  });

  afterEach(() => {
    if (originalGetBBox) Object.defineProperty(SVGElement.prototype, "getBBox", originalGetBBox);
    else delete (SVGElement.prototype as { getBBox?: unknown }).getBBox;
  });

  it("shows its source until the fence closes and the diagram has drawn", async () => {
    const { container, rerender } = render(<MessageResponse isStreaming>{open}</MessageResponse>);
    const source = () => container.querySelector('[data-streamdown="code-block"]');
    expect(source()).toHaveTextContent("Alpha --> Beta");
    expect(container.querySelector(".chat-mermaid")).toBeNull();

    rerender(<MessageResponse isStreaming>{closed}</MessageResponse>);
    expect(source()).toHaveTextContent("Alpha --> Beta");
    expect(container.querySelector(".chat-mermaid")).toHaveClass("invisible");

    await waitFor(() => expect(source()).toBeNull(), { timeout: 10_000 });
    expect(container.querySelector('svg[id^="mermaid-"]')).toHaveTextContent("Alpha");
    expect(container.querySelector(".chat-mermaid")).not.toHaveClass("invisible");
  }, 15_000);

  it("shows its source when the fence's language arrives after the fence opens", () => {
    const { container, rerender } = render(
      <MessageResponse isStreaming>{"Flow:\n\n```mer"}</MessageResponse>,
    );
    rerender(<MessageResponse isStreaming>{open}</MessageResponse>);

    expect(container.querySelector('[data-streamdown="code-block"]')).toHaveTextContent(
      "Alpha --> Beta",
    );
    expect(container.querySelector(".chat-mermaid")).toBeNull();
  });

  it("shows the source of a fence that arrives closed until the diagram has drawn", async () => {
    const { container } = render(<MessageResponse isStreaming>{closed}</MessageResponse>);
    const source = () => container.querySelector('[data-streamdown="code-block"]');
    expect(source()).toHaveTextContent("Alpha --> Beta");
    expect(container.querySelector(".chat-mermaid")).toHaveClass("invisible");

    await waitFor(() => expect(source()).toBeNull(), { timeout: 10_000 });
    expect(container.querySelector('svg[id^="mermaid-"]')).toHaveTextContent("Alpha");
  }, 15_000);

  it("draws an unclosed fence once the text stops streaming", async () => {
    const { container, rerender } = render(<MessageResponse isStreaming>{open}</MessageResponse>);
    rerender(<MessageResponse>{open}</MessageResponse>);

    await waitFor(
      () => expect(container.querySelector('[data-streamdown="code-block"]')).toBeNull(),
      {
        timeout: 10_000,
      },
    );
    expect(container.querySelector('svg[id^="mermaid-"]')).toHaveTextContent("Alpha");
  }, 15_000);

  it("still draws an unclosed fence once streaming stops on a chart surface", async () => {
    const { container, rerender } = render(
      <MessageResponse allowCharts isStreaming>
        {open}
      </MessageResponse>,
    );
    rerender(<MessageResponse allowCharts>{open}</MessageResponse>);

    await waitFor(() => expect(container.querySelector('svg[id^="mermaid-"]')).not.toBeNull(), {
      timeout: 10_000,
    });
  }, 15_000);

  it("replaces the source of a streamed fence that can't draw with the error card", async () => {
    const invalid = "```mermaid\nsequenceDiagram\n    A->>B: hi\n    Note over A,B: once; twice\n";
    const { container, rerender } = render(
      <MessageResponse isStreaming>{invalid}</MessageResponse>,
    );
    rerender(<MessageResponse isStreaming>{`${invalid}    A=>B: again\n\`\`\``}</MessageResponse>);

    const card = await screen.findByTestId("mermaid-error", {}, { timeout: 10_000 });
    await waitFor(() =>
      expect(container.querySelector('[data-streamdown="code-block"]')).toBeNull(),
    );
    expect(card).toBeVisible();
    expect(container.querySelector(".chat-mermaid")).not.toHaveClass("invisible");
  }, 15_000);

  it("draws a fence that never streamed without showing its source", () => {
    const { container } = render(<MessageResponse>{closed}</MessageResponse>);

    expect(container.querySelector('[data-streamdown="code-block"]')).toBeNull();
    expect(container.querySelector(".chat-mermaid")).not.toHaveClass("invisible");
  });

  it.each([
    ["an open fence", "```mermaid\nA", true],
    ["a closed fence", "```mermaid\nA\n```", false],
    ["a shorter closer", "````\nA\n```", true],
    ["a longer closer", "```\nA\n````", false],
    ["a closer of the other character", "~~~\nA\n```", true],
    ["a fence-like line with text after it", "```mermaid\nA\n```not-a-closer", true],
    ["a closer with trailing spaces", "```\nA\n```  \r", false],
    ["a fence indented four spaces", "    ```\nA", false],
    ["a tab-indented fence-like line inside a fence", "```mermaid\nA\n\t```", true],
    ["prose", "No code here.", false],
  ])("hasOpenCodeFence: %s", (_case, text, isOpen) => {
    expect(hasOpenCodeFence(text)).toBe(isOpen);
  });
});

it("leaves Escape to the fullscreen diagram while a question waits", async () => {
  vi.stubGlobal("IntersectionObserver", VisibleIntersectionObserver);
  const originalGetBBox = Object.getOwnPropertyDescriptor(SVGElement.prototype, "getBBox");
  Object.defineProperty(SVGElement.prototype, "getBBox", {
    configurable: true,
    value: () => ({ x: 0, y: 0, width: 100, height: 40 }),
  });
  const onReject = vi.fn();
  try {
    render(
      <>
        <MessageResponse>{"```mermaid\nflowchart LR\n  Alpha --> Beta\n```"}</MessageResponse>
        <AskUserQuestionForm
          elicitationId="elic_pick"
          questions={[
            { id: "pick", question: "Pick one", multiSelect: false, options: [{ label: "A" }] },
          ]}
          onSubmit={vi.fn()}
          onReject={onReject}
        />
      </>,
    );
    await waitFor(
      () => expect(document.querySelector('.chat-mermaid svg[id^="mermaid-"]')).not.toBeNull(),
      {
        timeout: 10_000,
      },
    );
    fireEvent.click(screen.getByTitle("View fullscreen"));
    expect(screen.getByTitle("Exit fullscreen")).toBeInTheDocument();
    // Focus stays on the page, outside the overlay.
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.queryByTitle("Exit fullscreen")).toBeNull();

    // Also when focus was tabbed back into the question behind the overlay.
    fireEvent.click(screen.getByTitle("View fullscreen"));
    const custom = screen.getByTestId("ask-user-question-custom-input");
    custom.focus();
    fireEvent.keyDown(custom, { key: "Escape" });
    expect(screen.queryByTitle("Exit fullscreen")).toBeNull();
    expect(onReject).not.toHaveBeenCalled();
  } finally {
    if (originalGetBBox) Object.defineProperty(SVGElement.prototype, "getBBox", originalGetBBox);
    else delete (SVGElement.prototype as { getBBox?: unknown }).getBBox;
  }
}, 15_000);

it("preserves ordinary code fences in reasoning", () => {
  const { container } = render(
    <Reasoning open>
      <ReasoningContent>{"```text\nplain code\n```"}</ReasoningContent>
    </Reasoning>,
  );
  expect(container.querySelector('[data-streamdown="code-block"]')).toHaveTextContent("plain code");
  expect(screen.queryByTitle("View fullscreen")).toBeNull();
  expect(screen.queryByRole("button", { name: "Toggle word wrap" })).toBeNull();
});

describe("MessageResponse tables", () => {
  const tableMarkdown = "| Name | Value |\n| --- | --- |\n| Alpha | One |";

  const notes = "Bring water and a light jacket for the windy walk by the shore";
  const header = "| Route | Distance | Time | Notes |\n| --- | ---: | --- | --- |\n";
  const wide = header + `| [Lake](https://example.com/walk) | 3 km | \`noon\` | ${notes} |`;

  let viewport: EventTarget & { matches: boolean };

  beforeEach(() => {
    viewport = Object.assign(new EventTarget(), { matches: true });
    const matchMedia = window.matchMedia;
    vi.stubGlobal("matchMedia", (query: string) =>
      query === "(width < 520px)" ? viewport : matchMedia(query),
    );
  });

  it("keeps linked headers in the scrolling grid, including after streaming updates", async () => {
    const { rerender } = render(<MessageResponse isStreaming>{wide}</MessageResponse>);
    expect(await screen.findByText(notes)).toHaveAttribute("data-label", "Notes");
    const linked = wide.replace("Route", "[Route](https://example.com/routes)");
    rerender(<MessageResponse isStreaming>{linked}</MessageResponse>);
    const link = await screen.findByRole("link", { name: "Route" });
    expect(link.closest("th")).not.toBeNull();
    expect(link.closest("table")).not.toHaveAttribute("data-chat-stackable");
    expect(screen.getByText(notes)).not.toHaveAttribute("data-label");
  });

  it("only labels inline tables below the stacking breakpoint", async () => {
    viewport.matches = false;
    render(<MessageResponse>{wide}</MessageResponse>);
    const cell = await screen.findByText(notes);
    expect(cell).not.toHaveAttribute("data-label");
    viewport.matches = true;
    act(() => {
      viewport.dispatchEvent(new Event("change"));
    });
    expect(cell).toHaveAttribute("data-label", "Notes");
    viewport.matches = false;
    act(() => {
      viewport.dispatchEvent(new Event("change"));
    });
    expect(cell).not.toHaveAttribute("data-label");
  });

  it("labels inline cells without changing their text, markup or fullscreen table", async () => {
    render(<MessageResponse>{wide}</MessageResponse>);
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("columnheader")).toHaveLength(4);
    const cells = within(table).getAllByRole("cell");
    expect(cells.map((cell) => cell.dataset.label)).toEqual(["Route", "Distance", "Time", "Notes"]);
    expect(cells.map((cell) => cell.textContent)).toEqual(["Lake", "3 km", "noon", notes]);
    expect(within(table).getByRole("link", { name: "Lake" })).toHaveAttribute(
      "href",
      "https://example.com/walk",
    );
    expect(within(table).getByText("noon").tagName).toBe("CODE");

    fireEvent.click(screen.getByTitle("View fullscreen"));
    const fullscreen = within(screen.getByRole("dialog")).getByRole("table");
    expect(fullscreen.querySelector("[data-label]")).toBeNull();
    expect(fullscreen.textContent).toBe(table.textContent);
  });

  it("labels appended rows and removes obsolete labels as the table changes", async () => {
    const response = (text: string) => <MessageResponse isStreaming>{text}</MessageResponse>;
    const { rerender } = render(response(wide));
    expect(await screen.findByText(notes)).toHaveAttribute("data-label", "Notes");
    const appended = wide + "\n| Ridge | 6 km | Dawn | Boots |";
    rerender(response(appended));
    expect(await screen.findByText("Boots")).toHaveAttribute("data-label", "Notes");
    rerender(response(appended.replace("Notes", "Gear")));
    await waitFor(() => expect(screen.getByText(notes)).toHaveAttribute("data-label", "Gear"));
    rerender(response(appended.replace(notes, "Water")));
    await screen.findByText("Water");
    expect(screen.getByRole("table").querySelector("[data-label]")).toBeNull();
  });

  it.each([
    ["compact", header + "| Lake | 3 km | Noon | Water |"],
    ["numeric", header + "| 1 | 2 | 3 | 1234567890 1234567890 1234567890 1234567890 |"],
    ["narrow", `| A | B | C |\n| - | - | - |\n| a | b | ${notes} |`],
    ["duplicate headers", wide.replace("Notes", "Route")],
    ["empty header", wide.replace("Notes", "")],
  ])("leaves %s tables alone", async (_kind, markdown) => {
    render(<MessageResponse>{markdown}</MessageResponse>);
    expect((await screen.findByRole("table")).querySelector("[data-label]")).toBeNull();
  });

  it.each(["colSpan", "rowSpan", "extra cell", "extra header row"])(
    "skips tables with %s",
    async (kind) => {
      render(
        <MessageResponse
          components={{
            thead: ({ children }) => (
              <thead>
                {children}
                {kind === "extra header row" && children}
              </thead>
            ),
            td: ({ children }) =>
              kind === "extra cell" ? (
                <>
                  <td>{children}</td>
                  <td />
                </>
              ) : (
                <td
                  colSpan={kind === "colSpan" ? 2 : undefined}
                  rowSpan={kind === "rowSpan" ? 2 : undefined}
                >
                  {children}
                </td>
              ),
          }}
        >
          {wide}
        </MessageResponse>,
      );
      const table = await screen.findByRole("table");
      expect(table).toHaveTextContent(notes);
      expect(table.querySelector("[data-label]")).toBeNull();
    },
  );

  it("opens inside the embed root, copies the table as TSV, and closes from the fullscreen control", async () => {
    class FakeClipboardItem {
      data: Record<string, Blob>;
      constructor(data: Record<string, Blob>) {
        this.data = data;
      }
    }
    const write = vi
      .fn<(items: [FakeClipboardItem]) => Promise<void>>()
      .mockResolvedValue(undefined);
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: { write },
    });
    const embedRoot = document.createElement("div");
    document.body.appendChild(embedRoot);
    setEmbedRoot(embedRoot);
    render(<MessageResponse>{tableMarkdown}</MessageResponse>);

    fireEvent.click(await screen.findByRole("button", { name: "View fullscreen" }));

    const dialog = within(embedRoot).getByRole("dialog", { name: "View fullscreen" });
    // Marks a full-window view, which clears the window's top inset (index.css).
    expect(dialog).toHaveAttribute("data-fullscreen-overlay");
    expect(document.documentElement).toHaveAttribute("data-fullscreen-overlay-open");
    expect(within(dialog).getByRole("cell", { name: "Alpha" })).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Copy table" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "TSV" }));
    await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
    const [item] = write.mock.calls[0]![0];
    expect(await item.data["text/plain"]!.text()).toBe("Name\tValue\nAlpha\tOne");

    fireEvent.click(within(dialog).getByRole("button", { name: "Exit fullscreen" }));
    expect(within(embedRoot).queryByRole("dialog", { name: "View fullscreen" })).toBeNull();
    expect(document.documentElement).not.toHaveAttribute("data-fullscreen-overlay-open");
    embedRoot.remove();
  });

  it("closes the fullscreen table with Escape", async () => {
    render(<MessageResponse>{tableMarkdown}</MessageResponse>);
    fireEvent.click(await screen.findByRole("button", { name: "View fullscreen" }));

    expect(screen.getByRole("dialog", { name: "View fullscreen" })).toBeInTheDocument();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "View fullscreen" })).toBeNull();
  });

  it("closes the fullscreen table with Escape without declining a pending approval", async () => {
    const { submitApproval } = useChatStore.getState();
    const submit = vi.fn();
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "elic_1", status: "pending" }] as AnyBlock[],
      submitApproval: submit,
    });
    try {
      renderHook(() => useApproveHotkey());
      render(<MessageResponse>{tableMarkdown}</MessageResponse>);
      // Opening fullscreen leaves focus on the page, outside the overlay.
      fireEvent.click(await screen.findByRole("button", { name: "View fullscreen" }));
      fireEvent.keyDown(document.body, { key: "Escape" });
      expect(screen.queryByRole("dialog", { name: "View fullscreen" })).toBeNull();
      expect(submit).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState({ blocks: [], submitApproval });
    }
  });
});

describe("MessageResponse code-block copy", () => {
  const map = "+-----+    +-----+\n| One |--->| Two |\n+-----+    +-----+";
  const tree = "Weekend\n|-- Pack\n|   |-- Water\n|   `-- Coat\n`-- Lunch";
  it.each([
    ["text", map],
    ["", tree],
    ["txt", "┌──────┐\n│ Lake │\n└──────┘"],
    ["plaintext", "Weekend\n├── Pack\n└── Lunch"],
    ["ascii", "+------+\n| Lake |\n+------+"],
  ])("starts %s diagrams unwrapped without changing the preference", async (language, diagram) => {
    const { container } = render(
      <MessageResponse>{`\`\`\`${language}\n${diagram}\n\`\`\``}</MessageResponse>,
    );
    await screen.findByRole("button", { name: "Copy Code" });
    expect(container.querySelector(".chat-code-block")).toHaveClass("chat-code-diagram");
    expect(container.querySelector(".chat-code-block")).not.toHaveClass("chat-code-wrap");
    expect(screen.getByRole("button", { name: "Toggle word wrap" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(readCodeBlockWordWrap()).toBe(true);
  });

  it.each([
    ["js", map],
    ["shell", tree],
    ["log", map],
    ["plain", tree],
    ["text", "| Name | Value |\n| --- | --- |\n| a | b |"],
    ["text", "INFO |-- starting\nINFO |-- running\nINFO `-- done"],
    ["text", "--- a/path\n+++ b/path\n@@ -1 +1 @@\n-old\n+new"],
    ["text", "Follow A ---> B, then C ---> D.\n|-- just one branch"],
    ["", "status\n|--verbose\n|--help"],
    ["", "echo '+---+'\necho '| A |'\necho '+---+'"],
    ["", "const lines = [\n  '+---+',\n  '| A |',\n  '+---+'\n];"],
  ])("keeps ordinary wrap controls for %s %s", async (language, code) => {
    const { container } = render(
      <MessageResponse>{`\`\`\`${language}\n${code}\n\`\`\``}</MessageResponse>,
    );
    await screen.findByRole("button", { name: "Toggle word wrap" });
    expect(container.querySelector(".chat-code-block")).toHaveClass("chat-code-wrap");
    expect(container.querySelector(".chat-code-diagram")).toBeNull();
  });

  it("wraps a detected result grid independently of other diagrams and ordinary code", async () => {
    const grid = "+----+-------+\n| id | name  |\n+----+-------+";
    const markdown = [grid, map, "ordinary text"]
      .map((code) => "```text\n" + code + "\n```")
      .join("\n\n");
    render(<MessageResponse>{markdown}</MessageResponse>);
    const [result, diagram, ordinary] = await screen.findAllByRole("button", {
      name: "Toggle word wrap",
    });
    expect(result).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(result);
    expect(result).toHaveAttribute("aria-pressed", "true");
    expect(result.closest(".chat-code-block")).toHaveClass("chat-code-wrap");
    expect(diagram).toHaveAttribute("aria-pressed", "false");
    expect(ordinary).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(result);
    expect(result).toHaveAttribute("aria-pressed", "false");
    expect(readCodeBlockWordWrap()).toBe(true);
  });

  it("only switches to a diagram when the fence closes, even while streaming", async () => {
    const open = "```text\n" + map + "\n";
    const { container, rerender } = render(<MessageResponse isStreaming>{open}</MessageResponse>);
    const toggle = await screen.findByRole("button", { name: "Toggle word wrap" });
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    rerender(<MessageResponse isStreaming>{open + "```"}</MessageResponse>);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Toggle word wrap" })).toHaveAttribute(
        "aria-pressed",
        "false",
      ),
    );
    expect(container.querySelector(".chat-code-block")).toHaveClass("chat-code-diagram");

    rerender(<MessageResponse mode="static">{open}</MessageResponse>);
    await screen.findByRole("button", { name: "Toggle word wrap" });
    expect(container.querySelector(".chat-code-block")).toHaveClass("chat-code-wrap");
  });

  it("wraps code by default and exposes the wrap state through the toggle", async () => {
    const { container } = render(
      <MessageResponse>{"```ts\nconst value = 'horizontalScrolling';\n```"}</MessageResponse>,
    );

    const toggle = await screen.findByRole("button", { name: "Toggle word wrap" });
    const block = container.querySelector(".chat-code-block");
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(block).toHaveClass("chat-code-wrap");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(block).not.toHaveClass("chat-code-wrap");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(block).toHaveClass("chat-code-wrap");
  });

  it("applies one block's wrap toggle to every code block and keeps it after a remount", async () => {
    const markdown = "```ts\nconst first = 1;\n```\n\n```py\nsecond = 2\n```";
    const firstRender = render(<MessageResponse>{markdown}</MessageResponse>);
    const toggles = await screen.findAllByRole("button", { name: "Toggle word wrap" });
    expect(toggles).toHaveLength(2);

    fireEvent.click(toggles[0]!);
    for (const toggle of toggles) expect(toggle).toHaveAttribute("aria-pressed", "false");
    for (const block of firstRender.container.querySelectorAll(".chat-code-block")) {
      expect(block).not.toHaveClass("chat-code-wrap");
    }

    // A fresh render stands in for a refresh or another session's transcript.
    firstRender.unmount();
    render(<MessageResponse>{"```sh\necho later\n```"}</MessageResponse>);
    const laterToggle = await screen.findByRole("button", { name: "Toggle word wrap" });
    expect(laterToggle).toHaveAttribute("aria-pressed", "false");
    expect(readCodeBlockWordWrap()).toBe(false);
  });

  it.each([
    ["ts", "const value = 1;\nconsole.log(value);"],
    ["text", map],
  ])("copies the exact %s fence through the fallback path", async (language, code) => {
    const copiedText: string[] = [];
    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: undefined,
    });
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn((command: string) => {
        expect(command).toBe("copy");
        const event = new Event("copy", {
          bubbles: true,
          cancelable: true,
        }) as ClipboardEvent;
        Object.defineProperty(event, "clipboardData", {
          configurable: true,
          value: {
            setData: (type: string, value: string) => {
              expect(type).toBe("text/plain");
              copiedText.push(value);
            },
          },
        });
        document.dispatchEvent(event);
        return true;
      }),
    });

    render(<MessageResponse>{`\`\`\`${language}\n${code}\n\`\`\``}</MessageResponse>);

    fireEvent.click(await screen.findByRole("button", { name: "Copy Code" }));

    await waitFor(() => {
      expect(copiedText).toEqual([code + "\n"]);
    });
    expect(screen.getByRole("button", { name: "Download file" })).toBeInTheDocument();
  });
});

describe("MessageResponse vega-lite charts", () => {
  const spec = JSON.stringify({
    data: { values: [{ team: "A", wins: 3 }] },
    mark: "bar",
    encoding: { x: { field: "team", type: "nominal" }, y: { field: "wins", type: "quantitative" } },
  });
  const closed = `Results:\n\n\`\`\`vega-lite\n${spec}\n\`\`\`\n`;
  const response = (
    text: string,
    {
      allowCharts = true,
      enabled = true,
      isStreaming = false,
      mode = undefined as "static" | "streaming" | undefined,
    } = {},
  ) => (
    <CapabilitiesProvider
      info={{ ...FALLBACK_SERVER_INFO, features: { vega_lite_charts: enabled } }}
    >
      <MessageResponse allowCharts={allowCharts} isStreaming={isStreaming} mode={mode}>
        {text}
      </MessageResponse>
    </CapabilitiesProvider>
  );

  it("draws a closed fence as a chart", async () => {
    const { container } = render(response(closed));

    const chart = await screen.findByTestId("vega-lite-chart");
    await waitFor(() => expect(chart.querySelector("g.mark-rect path")).not.toBeNull());
    expect(container.querySelector('[data-streamdown="code-block"]')).toBeNull();
  });

  it.each([
    ["the feature is off", { enabled: false }],
    ["the surface doesn't allow charts", { allowCharts: false }],
  ])("keeps the spec as code when %s", async (_label, options) => {
    const { container } = render(response(closed, options));

    await waitFor(() =>
      expect(container.querySelector('[data-streamdown="code-block"]')).toHaveTextContent('"team"'),
    );
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();
  });

  it("streams an open fence as code and draws once it closes", async () => {
    const open = `Results:\n\n\`\`\`vega-lite\n${spec}\n`;
    const codeBlock = () => container.querySelector('[data-streamdown="code-block"]');
    const { container, rerender } = render(response(open, { isStreaming: true }));
    expect(codeBlock()).toHaveTextContent('"team"');
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();

    // The reply stops before the closing fence: the complete JSON still stays code.
    rerender(response(open));
    await waitFor(() => expect(codeBlock()).toHaveTextContent('"team"'));
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();

    rerender(response(closed));

    expect(await screen.findByTestId("vega-lite-chart")).toBeInTheDocument();
  });

  it("keeps an unclosed repeat of a closed chart as code in static text", async () => {
    const repeated = `${closed}\nAgain:\n\n\`\`\`vega-lite\n${spec}\n`;
    const { container } = render(response(repeated, { mode: "static" }));

    await waitFor(() => expect(screen.getAllByTestId("vega-lite-chart")).toHaveLength(1));
    expect(container.querySelector('[data-streamdown="code-block"]')).toHaveTextContent('"team"');
  });

  it.each([
    ["a tilde fence", `~~~vega-lite\n${spec}\n~~~\n`],
    ["a fence on a list marker", `1. \`\`\`vega-lite\n   ${spec}\n   \`\`\`\n`],
    ["a fence in a blockquote", `> \`\`\`vega-lite\n> ${spec}\n> \`\`\`\n`],
    ["a longer closing fence", `\`\`\`vega-lite\n${spec}\n\`\`\`\`\n`],
    ["a blockquote in a wide list item", `10. > \`\`\`vega-lite\n    > ${spec}\n    > \`\`\`\n`],
    ["a task-list fence", `- [ ] todo\n  \`\`\`vega-lite\n  ${spec}\n  \`\`\`\n`],
  ])("draws %s once it closes", async (_label, text) => {
    render(response(text, { mode: "static" }));

    expect(await screen.findByTestId("vega-lite-chart")).toBeInTheDocument();
  });

  it.each([
    ["a tilde fence", `~~~vega-lite\n${spec}\n`],
    ["a fence on a list marker", `1. \`\`\`vega-lite\n   ${spec}\n`],
    ["a fence in a blockquote", `> \`\`\`vega-lite\n> ${spec}\n`],
    ["an indented fence whose closer is indented 4", ` \`\`\`vega-lite\n${spec}\n    \`\`\`\n`],
    [
      "a task-list fence whose closer is 4 past the item",
      `- [ ] todo\n  \`\`\`vega-lite\n  ${spec}\n      \`\`\`\n`,
    ],
    [
      "a blockquoted fence whose closer follows a tab",
      `>\t\`\`\`vega-lite\n> ${spec}\n>\t  \`\`\`\n`,
    ],
    ["a footnote's fence", `Note[^1]\n\n[^1]: \`\`\`vega-lite\n    ${spec}\n`],
  ])("keeps %s that never closed as code after streaming stops", async (_label, text) => {
    const codeBlock = () => document.querySelector('[data-streamdown="code-block"]');
    const { rerender, unmount } = render(response(text, { isStreaming: true }));

    rerender(response(text));
    await waitFor(() => expect(codeBlock()).toHaveTextContent('"team"'));
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();
    unmount();

    // Finished text renders in static mode, as BlockRenderer does.
    render(response(text, { mode: "static" }));
    await waitFor(() => expect(codeBlock()).toHaveTextContent('"team"'));
    expect(screen.queryByTestId("vega-lite-chart")).toBeNull();
  });

  it("keeps GitHub-flavored Markdown on chart surfaces", () => {
    const markdown = "| a |\n| - |\n| 1 |\n\n~~old~~ and https://example.com";
    const { container } = render(response(markdown, { mode: "static" }));

    expect(container.querySelector("table")).not.toBeNull();
    expect(container.querySelector("del")).toHaveTextContent("old");
    expect(container.querySelector("a")).toHaveTextContent("https://example.com");
  });
});

describe("MessageResponse shell drafts", () => {
  it("requires chat opt-in and opens the exact shell code through an icon-only control", async () => {
    const open = vi.fn();
    const command = "printf 'hello\\n'\npwd\n";
    const response = (allowShellCommands: boolean, language = "bash") => (
      <ShellCommandContext.Provider value={{ open, disabled: false }}>
        <MessageResponse allowShellCommands={allowShellCommands}>
          {`\`\`\`${language}\n${command}\`\`\``}
        </MessageResponse>
      </ShellCommandContext.Provider>
    );
    const { rerender } = render(response(false));
    expect(screen.queryByRole("button", { name: "Run in a new shell" })).toBeNull();

    rerender(response(true));
    const button = await screen.findByRole("button", { name: "Run in a new shell" });
    expect(button.textContent).toBe("");
    expect(button).toHaveAttribute("title", "Run in a new shell");
    fireEvent.click(button);
    expect(open).toHaveBeenCalledExactlyOnceWith(command, "bash");
    expect(screen.getByRole("button", { name: "Copy Code" })).toBeInTheDocument();

    rerender(response(true, "python"));
    expect(screen.queryByRole("button", { name: "Run in a new shell" })).toBeNull();
  });

  it("disables the action for streaming, incomplete, empty, or unavailable shell drafts", async () => {
    const open = vi.fn();
    const complete = "```sh\nprintf hello\n```";
    const { rerender } = render(<></>);
    for (const [source, isStreaming, disabled] of [
      [complete, true, false],
      ["```sh\nprintf hello", false, false],
      ["```sh\n  \n```", false, false],
      [complete, false, true],
    ] as const) {
      rerender(
        <ShellCommandContext.Provider value={{ open, disabled }}>
          <MessageResponse allowShellCommands isStreaming={isStreaming} mode="static">
            {source}
          </MessageResponse>
        </ShellCommandContext.Provider>,
      );
      const button = await screen.findByRole("button", { name: "Run in a new shell" });
      expect(button).toBeDisabled();
      fireEvent.click(button);
    }
    expect(open).not.toHaveBeenCalled();
  });
});

it("keeps named message actions keyboard operable and respects disabled actions", async () => {
  const user = userEvent.setup();
  const copy = vi.fn();
  const fork = vi.fn();
  render(
    <MessageActions>
      <MessageAction label="Copy response" onClick={copy}>
        <span aria-hidden>C</span>
      </MessageAction>
      <MessageAction label="Fork response" disabled onClick={fork}>
        <span aria-hidden>F</span>
      </MessageAction>
    </MessageActions>,
  );
  await user.tab();
  expect(screen.getByRole("button", { name: "Copy response" })).toHaveFocus();
  await user.keyboard("{Enter}");
  expect(copy).toHaveBeenCalledOnce();
  await user.click(screen.getByRole("button", { name: "Fork response" }));
  expect(fork).not.toHaveBeenCalled();
});
