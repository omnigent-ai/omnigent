// End-to-end rendering of a markdown link whose href is a workspace file.
//
// Agents link files they just wrote (`[foo.md](/abs/ws/foo.md)`). Two ways this
// used to go wrong, both reproduced here so a regression is loud:
//
//   - An absolute path stayed a real anchor, so clicking it navigated the app
//     origin and the server answered {"detail":"Not Found"}.
//   - A path with no leading slash had its href stripped and " [blocked]"
//     appended, which read as though the app had censored the link.
//
// Both should instead open the FileViewer, exactly as an inline-code path does.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { FoldedTicketMarkdown } from "@/projectHome/FactoryTicketMarkdown";
import type { LoadedTicketPullRequests } from "@/projectHome/FactoryTicketPullRequests";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FileActionHost } from "@/shell/fileCommands/FileActionHost";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import type * as SandboxAutoWakeModule from "@/hooks/useSandboxAutoWake";
import {
  mentionPillMarkdown,
  type PersonMentionForm,
  type RoleMentionForm,
} from "@/lib/mentionPills";
import { userColor } from "@/lib/userBadge";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { ToolCard } from "./ToolCard";
import type * as EditorLinksModule from "@/lib/editorLinks";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useWorkspaceChangedFiles } from "@/hooks/useWorkspaceChangedFiles";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

const { launchEditorLinkMock, editorHost } = vi.hoisted(() => ({
  launchEditorLinkMock: vi.fn(),
  editorHost: { local: null as string | null, ssh: null as string | null },
}));
vi.mock("@/lib/editorLinks", async (importOriginal) => ({
  ...(await importOriginal<typeof EditorLinksModule>()),
  launchEditorLink: launchEditorLinkMock,
}));
vi.mock("@/lib/desktopHostId", () => ({ useDesktopHostId: () => editorHost.local }));
vi.mock("@/hooks/useHostSshTarget", () => ({
  useHostSshTarget: (hostId: string | null) => (hostId ? editorHost.ssh : null),
}));

vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
import { showToast } from "@/components/ui/toast";

const { copyTextMock } = vi.hoisted(() => ({
  copyTextMock: vi.fn<(text: string) => Promise<void>>(),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
const { requestSandboxWakeMock, workspaceHealth } = vi.hoisted(() => ({
  requestSandboxWakeMock: vi.fn(),
  workspaceHealth: {
    runnerOnline: undefined as boolean | undefined,
    hostOnline: undefined as boolean | null | undefined,
  },
}));
vi.mock("@/hooks/useSandboxAutoWake", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxAutoWakeModule>()),
  requestSandboxWake: requestSandboxWakeMock,
}));
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionRunnerOnline: () => workspaceHealth.runnerOnline,
  useSessionHostOnline: () => workspaceHealth.hostOnline,
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
import { toast } from "sonner";

const toastMock = vi.mocked(showToast);
const fetchMock = vi.fn();

beforeEach(() => {
  launchEditorLinkMock.mockReset();
  editorHost.local = null;
  editorHost.ssh = null;
  fetchMock.mockReset();
  toastMock.mockReset();
  copyTextMock.mockReset().mockResolvedValue(undefined);
  requestSandboxWakeMock.mockReset();
  workspaceHealth.runnerOnline = undefined;
  workspaceHealth.hostOnline = undefined;
  vi.mocked(toast.success).mockReset();
  vi.mocked(toast.error).mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Error",
    json: async () => body,
  } as unknown as Response;
}

// Absolute (base=host) listings echo entries as names relative to the listed
// dir, with the dir itself in `base` — mirror that wire shape so what's
// tested includes the existence check re-attaching the dir.
function dirListing(paths: string[]): Response {
  const parent = paths.length ? paths[0].slice(0, paths[0].lastIndexOf("/")) || "/" : "/";
  return jsonResponse({
    object: "list",
    base: parent,
    data: paths.map((path) => ({
      id: path,
      name: path.split("/").pop(),
      path: path.split("/").pop(),
      type: "file",
      bytes: 5,
      modified_at: 1,
    })),
    has_more: false,
  });
}

const WORKSPACE = "/home/u/ws";

async function settleQueries(): Promise<void> {
  for (let tick = 0; tick < 5; tick += 1) {
    // oxlint-disable-next-line no-await-in-loop
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        }),
    );
  }
}

// Module scope so the provider value is a constant (jsx-no-constructed-context-values);
// `renderMarkdown` swaps the changed-file list and resets the spy per test.
const openFile = vi.fn();
let changedPaths: string[] = [];
const FILE_VIEWER = {
  openFile,
  openGithubTab: () => {},
  isChangedPath: (p: string) => changedPaths.includes(p),
  conversationId: undefined as string | undefined,
  workspaceRoot: WORKSPACE as string | null,
  workspaceHome: "/home/u" as string | null,
  sandboxResumable: false,
  sessionHostId: null as string | null,
};

// Same shape, but with a live conversation id so the existence check can run
// (its query is disabled without one — exactly what the base fixture relies
// on to keep those tests network-free).
const FILE_VIEWER_WITH_SESSION = {
  ...FILE_VIEWER,
  conversationId: "conv_1",
};

/** A server with the tabs sidebar on, whose window-wide host runs file actions. */
const TABS_SIDEBAR_SERVER = { features: { workspace_sidebar_v2: true } } as unknown as ServerInfo;

function textUnderPointer(container: Element, word: string) {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node && !node.textContent!.includes(word)) node = walker.nextNode();
  const link = node?.parentElement?.closest('[data-streamdown="link"]');
  return { node: node!, target: link ?? container };
}

function renderMarkdown(
  markdown: string,
  changed: string[] = [],
  viewer: typeof FILE_VIEWER = FILE_VIEWER,
  serverInfo: ServerInfo | "loading" = "loading",
  // The window's file action host, as the app shell mounts it with the tabs sidebar.
  {
    host = serverInfo !== "loading",
    personMentions = [],
    roleMentions = [],
    folded = false,
    content,
    linkedPullRequests,
  }: {
    host?: boolean;
    personMentions?: readonly PersonMentionForm[];
    roleMentions?: readonly RoleMentionForm[];
    folded?: boolean;
    content?: React.ReactNode;
    linkedPullRequests?: LoadedTicketPullRequests;
  } = {},
): (nextViewer: typeof FILE_VIEWER) => void {
  changedPaths = changed;
  openFile.mockClear();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const tree = (currentViewer: typeof FILE_VIEWER) => (
    <QueryClientProvider client={client}>
      <CapabilitiesContext.Provider value={serverInfo}>
        <FileViewerContext.Provider value={currentViewer}>
          {host && <FileActionHost />}
          {content ??
            (folded ? (
              <MemoryRouter>
                <FoldedTicketMarkdown
                  personMentions={personMentions}
                  roleMentions={roleMentions}
                  linkedPullRequests={linkedPullRequests}
                >
                  {markdown}
                </FoldedTicketMarkdown>
              </MemoryRouter>
            ) : (
              <FilePathAwareMessageResponse
                personMentions={personMentions}
                roleMentions={roleMentions}
              >
                {markdown}
              </FilePathAwareMessageResponse>
            ))}
        </FileViewerContext.Provider>
      </CapabilitiesContext.Provider>
    </QueryClientProvider>
  );
  // Re-renders the same mount with another viewer, as when the environment answers.
  const { rerender } = render(tree(viewer));
  return (nextViewer) => rerender(tree(nextViewer));
}

describe("markdown links to workspace files", () => {
  it("plays an existing root-level recording outside the changed-file list", async () => {
    fetchMock.mockResolvedValue(dirListing(["demo.webm"]));
    renderMarkdown("[Screen recording](demo.webm)", [], FILE_VIEWER_WITH_SESSION);

    expect(
      await screen.findByRole("button", { name: "Play video: Screen recording" }),
    ).toBeVisible();
    fireEvent.click(screen.getAllByRole("button", { name: "Screen recording" })[0]);
    expect(openFile).toHaveBeenCalledWith("demo.webm");
  });

  it("keeps recording links in the text and plays them in one row after it", () => {
    renderMarkdown(
      "See the [before clip](before.webm) and the [after clip](after.webm) for details.",
      ["before.webm", "after.webm"],
      FILE_VIEWER_WITH_SESSION,
    );

    // The sentence reads unbroken: both links stay where they were written.
    const paragraph = screen.getByText(/^See the/);
    expect(paragraph).toHaveTextContent("See the before clip and the after clip for details.", {
      normalizeWhitespace: true,
    });
    const link = within(paragraph).getByRole("button", { name: "before clip" });
    expect(link).toHaveAttribute("title", "before.webm");
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("before.webm");

    const before = screen.getByRole("button", { name: "Play video: before clip" });
    const after = screen.getByRole("button", { name: "Play video: after clip" });
    const row = screen.getByTestId("message-videos");
    expect(row).toContainElement(before);
    expect(row).toContainElement(after);
    expect(paragraph).not.toContainElement(before);
    expect(paragraph.compareDocumentPosition(row)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(before.compareDocumentPosition(after)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it("renders direct remote video links but leaves ordinary links alone", () => {
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => {});
    renderMarkdown(
      "[Demo](https://example.com/demo.mp4?signature=abc) and [docs](https://example.com/page)",
    );
    expect(document.querySelectorAll("video")).toHaveLength(0);
    const demo = screen.getByRole("link", { name: "Demo" });
    expect(demo).toHaveAttribute("href", "https://example.com/demo.mp4?signature=abc");
    expect(demo).toHaveAttribute("title", "https://example.com/demo.mp4?signature=abc");
    const docs = screen.getByRole("link", { name: "docs" });
    expect(docs).toHaveAttribute("href", "https://example.com/page");
    expect(docs).toHaveAttribute("target", "_blank");
    fireEvent.click(screen.getByRole("button", { name: "Play video: Demo" }));
    expect(document.querySelectorAll("video")).toHaveLength(1);
    expect(document.querySelector("video")).toHaveAttribute(
      "src",
      "https://example.com/demo.mp4?signature=abc",
    );
    expect(screen.getByRole("link", { name: "docs" })).toBe(docs);
    expect(openFile).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("opens the FileViewer for an absolute path instead of navigating", () => {
    renderMarkdown(`[proposal.md](${WORKSPACE}/docs/proposal.md)`, ["docs/proposal.md"]);

    const link = screen.getByRole("button", { name: "proposal.md" });
    // No href at all: the parked fragment must not survive as clickable.
    expect(link).not.toHaveAttribute("href");

    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("docs/proposal.md");
  });

  it("opens the FileViewer for a relative path instead of showing it as blocked", () => {
    renderMarkdown("[notes.md](docs/notes.md)", ["docs/notes.md"]);

    expect(screen.queryByText(/\[blocked\]/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "notes.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
  });

  it("opens on keyboard activation", () => {
    renderMarkdown("[notes.md](docs/notes.md)", ["docs/notes.md"]);

    fireEvent.keyDown(screen.getByRole("button", { name: "notes.md" }), { key: "Enter" });
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
  });

  it("keeps recognized file paths clickable while asleep and requests a wake only on activation", () => {
    workspaceHealth.runnerOnline = false;
    workspaceHealth.hostOnline = false;
    renderMarkdown(
      "[reports/output.csv](reports/output.csv), see `reports/chart.png` and [src/app.ts](src/app.ts)",
      ["src/app.ts"],
      { ...FILE_VIEWER_WITH_SESSION, sandboxResumable: true },
    );

    const linkedFile = screen.getByRole("button", { name: "reports/output.csv" });
    const inlineFile = screen.getByRole("button", { name: "reports/chart.png" });
    // Open only to wake the sandbox, they keep the text colour until a listing confirms them.
    expect(linkedFile).toHaveAttribute("data-unverified");
    expect(inlineFile).toHaveAttribute("data-unverified");
    expect(screen.getByRole("button", { name: "src/app.ts" })).not.toHaveAttribute(
      "data-unverified",
    );
    expect(requestSandboxWakeMock).not.toHaveBeenCalled();
    expect(openFile).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();

    fireEvent.click(linkedFile);
    expect(requestSandboxWakeMock).toHaveBeenCalledOnce();
    expect(requestSandboxWakeMock).toHaveBeenCalledWith("conv_1");
    expect(openFile).toHaveBeenCalledWith("reports/output.csv");

    fireEvent.click(inlineFile);
    expect(requestSandboxWakeMock).toHaveBeenCalledTimes(2);
    expect(openFile).toHaveBeenLastCalledWith("reports/chart.png");
  });

  it("resolves an absolute path against the bound workspace until the environment answers", () => {
    workspaceHealth.runnerOnline = false;
    workspaceHealth.hostOnline = false;
    const asleepViewer = {
      ...FILE_VIEWER_WITH_SESSION,
      workspaceRoot: null,
      workspaceHome: null,
      pendingWorkspaceRoot: WORKSPACE,
      sandboxResumable: true,
    };
    const answer = renderMarkdown(
      `\`${WORKSPACE}/reports/chart.png\` and [~/ws/notes.md](~/ws/notes.md)`,
      [],
      asleepViewer,
    );

    fireEvent.click(screen.getByRole("button", { name: `${WORKSPACE}/reports/chart.png` }));
    expect(openFile).toHaveBeenCalledWith("reports/chart.png");
    // With no home to expand `~`, the link stays plain text rather than reading as dead.
    expect(screen.queryByRole("button", { name: "~/ws/notes.md" })).toBeNull();
    expect(screen.getByText("~/ws/notes.md")).toBeInTheDocument();

    // Once the environment answers with its root, the same link opens the same file.
    const answeredViewer = {
      ...asleepViewer,
      workspaceRoot: WORKSPACE,
      workspaceHome: "/home/u",
      pendingWorkspaceRoot: null,
    };
    openFile.mockClear();
    answer(answeredViewer);
    fireEvent.click(screen.getByRole("button", { name: `${WORKSPACE}/reports/chart.png` }));
    expect(openFile).toHaveBeenCalledExactlyOnceWith("reports/chart.png");
  });

  it("does not make an unavailable non-resumable host look openable", () => {
    workspaceHealth.runnerOnline = false;
    workspaceHealth.hostOnline = false;
    renderMarkdown("[reports/output.csv](reports/output.csv)", [], FILE_VIEWER_WITH_SESSION);

    expect(screen.queryByRole("button", { name: "reports/output.csv" })).toBeNull();
    expect(requestSandboxWakeMock).not.toHaveBeenCalled();
  });

  it("preserves a root-level filename with a cited line through sanitization", () => {
    renderMarkdown("[README.md](README.md:12:3)", ["README.md"]);

    expect(screen.queryByText(/\[blocked\]/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "README.md" }));
    expect(openFile).toHaveBeenCalledWith("README.md", { line: 12, column: 3 });
  });

  it("leaves an external link as a real anchor", () => {
    renderMarkdown("[docs](https://example.com/page)");

    const link = screen.getByRole("link", { name: "docs" });
    expect(link).toHaveAttribute("href", "https://example.com/page");
  });

  it("adds a PR icon while preserving descriptive link text and its destination", () => {
    const href = "https://github.com/acme/app/pull/42#discussion_r123";
    renderMarkdown(`[Fix rendering](${href})`);

    const link = screen.getByRole("link", { name: "Fix rendering" });
    expect(link).toHaveAttribute("href", href);
    expect(link).toHaveAttribute("title", href);
    expect(link.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });

  it("shortens an autolinked PR URL without changing its destination", () => {
    const href = "https://github.com/acme/app/pull/42";
    renderMarkdown(href);

    expect(screen.getByRole("link", { name: "app#42" })).toHaveAttribute("href", href);
  });

  it("preserves formatting and surrounding prose in a descriptive PR link", () => {
    const href = "https://github.com/acme/app/pull/42";
    renderMarkdown(`See [**Fix** rendering on narrow screens](${href}) before merging.`);

    const link = screen.getByRole("link", { name: "Fix rendering on narrow screens" });
    expect(link).toHaveAttribute("href", href);
    expect(link.querySelector('[data-streamdown="strong"]')).toHaveTextContent("Fix");
    expect(link.parentElement).toHaveTextContent(
      "See Fix rendering on narrow screens before merging.",
    );
  });

  it.each([
    "https://github.com/acme/app/pull/42/files",
    "https://github.com.example.com/acme/app/pull/42",
    "https://example.com/acme/app/pull/42",
  ])("preserves ordinary URL labels for %s", (href) => {
    renderMarkdown(href);

    const link = screen.getByRole("link", { name: href });
    expect(link).toHaveAttribute("href", href);
    expect(link.querySelector("svg")).toBeNull();
  });

  // Overriding the `a` slot replaces Streamdown's link component, so its
  // styling and marker attribute have to be reproduced. index.css keys the
  // pointer cursor and the table-cell overflow-wrap rule (which stops a
  // link-only table column collapsing to ~2ch) on the attribute.
  it.each([
    ["an external link", "[docs](https://example.com/page)", "docs", [] as string[]],
    ["a workspace file link", "[notes.md](docs/notes.md)", "notes.md", ["docs/notes.md"]],
  ])("keeps Streamdown's link styling on %s", (_label, markdown, name, changed) => {
    renderMarkdown(markdown, changed);

    const link = screen.getByText(name).closest("a");
    expect(link).toHaveAttribute("data-streamdown", "link");
    expect(link).toHaveClass("wrap-anywhere", "font-medium", "text-link", "underline");
  });

  it("keeps the source hast node out of the DOM", () => {
    // Streamdown passes `node` to every override; spreading it onto the element
    // renders a literal node="[object Object]" attribute.
    renderMarkdown("[docs](https://example.com/page) and `docs/notes.md`", ["docs/notes.md"]);

    expect(screen.getByRole("link", { name: "docs" })).not.toHaveAttribute("node");
    expect(screen.getByRole("button", { name: "docs/notes.md" })).not.toHaveAttribute("node");
  });

  it("renders a path that names no workspace file as plain text, not a dead link", () => {
    // Not in the changed list and no conversation id, so no existence check can
    // confirm it, so it must not become an anchor on the parked fragment.
    renderMarkdown("[ghost.md](docs/ghost.md)");

    expect(screen.queryByRole("link", { name: "ghost.md" })).toBeNull();
    expect(screen.queryByRole("button", { name: "ghost.md" })).toBeNull();
    expect(screen.getByText("ghost.md")).toBeInTheDocument();
    expect(screen.queryByText(/\[blocked\]/)).toBeNull();
  });

  it("still linkifies an inline-code path", () => {
    renderMarkdown("see `docs/notes.md` for detail", ["docs/notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "docs/notes.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
  });
});

describe("web addresses in inline code", () => {
  it("leaves an address in a fenced block as code", () => {
    renderMarkdown("```\nhttp://localhost:3000/report\n```");

    expect(screen.getByText("http://localhost:3000/report")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("keeps a written link's own href when its text is a code-formatted address", () => {
    renderMarkdown("[`http://localhost:3000/report`](https://example.com/elsewhere)");

    const link = screen.getByRole("link");
    expect(link).toHaveAttribute("href", "https://example.com/elsewhere");
    expect(within(link).getByText("http://localhost:3000/report").tagName).toBe("CODE");
    expect(screen.getAllByRole("link")).toHaveLength(1);
  });

  it("keeps an address in a raw HTML link literal", () => {
    renderMarkdown('<a href="https://example.com/outer">`https://example.com/inner`</a>');

    const code = screen.getByText("https://example.com/inner");
    expect(code.tagName).toBe("CODE");
    expect(screen.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
      "https://example.com/outer",
    ]);
    expect(code.closest("a")).toHaveAttribute("href", "https://example.com/outer");
  });

  it("links an address after raw HTML that is shown as text", () => {
    renderMarkdown("", [], FILE_VIEWER, "loading", {
      content: (
        <FilePathAwareMessageResponse literalHtml>
          {'<a href="https://example.com/outer"> then `https://example.com/inner`'}
        </FilePathAwareMessageResponse>
      ),
    });

    expect(screen.getByText(/<a href=/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "https://example.com/inner" })).toHaveAttribute(
      "href",
      "https://example.com/inner",
    );
  });

  it("never looks up a bare local address as a workspace file", async () => {
    fetchMock.mockResolvedValue(dirListing([]));
    vi.spyOn(window, "open").mockReturnValue(null);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    renderMarkdown("Open `localhost:3000/report`", [], FILE_VIEWER_WITH_SESSION);

    const link = screen.getByRole("link", { name: "localhost:3000/report" });
    expect(link).toHaveAttribute("href", "http://localhost:3000/report");
    fireEvent.click(link);
    // Let a lookup, had one been scheduled, reach fetch.
    await act(async () => {});
    expect(fetchMock).not.toHaveBeenCalled();
    expect(openFile).not.toHaveBeenCalled();
  });

  it("links a video address without a player that would fetch it", () => {
    renderMarkdown("See `https://example.com/demo.mp4`", [], FILE_VIEWER_WITH_SESSION);

    expect(screen.getByRole("link", { name: "https://example.com/demo.mp4" })).toHaveAttribute(
      "href",
      "https://example.com/demo.mp4",
    );
    expect(screen.queryByRole("button", { name: /Play video/ })).toBeNull();
    expect(document.querySelectorAll("video")).toHaveLength(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("shows a pull request address as written", () => {
    const url = "https://github.com/example/repo/pull/12";
    renderMarkdown(`Review \`${url}\``);

    const link = screen.getByRole("link");
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveTextContent(new RegExp(`^${url}$`));
    expect(link.querySelector("svg")).toBeNull();
  });
});

// A markdown link destination is a URL, so a filename with spaces arrives
// percent-encoded (`My%20Notes.md`). The stored path must be the real filename
// — but an encoded `#` or `:` in a filename must never be decoded into citation
// syntax, or the opener would open the sibling `report.md` at line 12 instead.
describe("percent-encoded file links", () => {
  it("opens a link whose filename has spaces", () => {
    renderMarkdown("[notes](docs/My%20Notes.md)", ["docs/My Notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "notes" }));
    expect(openFile).toHaveBeenCalledWith("docs/My Notes.md");
  });

  it("opens a link whose filename has spaces at its cited line", () => {
    renderMarkdown("[notes](docs/My%20Notes.md#L12)", ["docs/My Notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "notes" }));
    expect(openFile).toHaveBeenCalledWith("docs/My Notes.md", { line: 12 });
  });

  it.each([
    ["docs/report.md%23L12", "docs/report.md#L12"],
    ["docs/report.md%3A12", "docs/report.md:12"],
  ])("never opens the sibling of a literal filename linked as %s", (href, literal) => {
    // Both the literal filename and the file a decoded citation would point at
    // exist. Opening `docs/report.md` at line 12 here would be the wrong file.
    renderMarkdown(`[report](${href})`, ["docs/report.md", literal]);

    expect(screen.queryByRole("button", { name: "report" })).toBeNull();
    expect(screen.getByText("report")).toBeInTheDocument();
    expect(openFile).not.toHaveBeenCalled();
  });
});

// Agents emit both compiler-style `path:line[:column]` and source-link-style
// `path#Lline[-Lend]` citations. Every path presentation supported by chat must
// preserve the first cited line while still resolving to a workspace-relative
// filename.
describe("cited positions", () => {
  it.each([
    ["relative colon", "`docs/notes.md:12`", "docs/notes.md:12", "docs/notes.md", 12],
    ["relative line+column", "`docs/notes.md:12:7`", "docs/notes.md:12:7", "docs/notes.md", 12, 7],
    ["relative hash line", "`docs/notes.md#L13`", "docs/notes.md#L13", "docs/notes.md", 13],
    [
      "relative hash line+column",
      "`docs/notes.md#L14C3`",
      "docs/notes.md#L14C3",
      "docs/notes.md",
      14,
      3,
    ],
    [
      "absolute",
      `\`${WORKSPACE}/docs/notes.md:16\``,
      `${WORKSPACE}/docs/notes.md:16`,
      "docs/notes.md",
      16,
    ],
    ["home-relative", "`~/ws/docs/notes.md#L17`", "~/ws/docs/notes.md#L17", "docs/notes.md", 17],
    [
      "root basename",
      `\`${WORKSPACE}/README.md#L18\``,
      `${WORKSPACE}/README.md#L18`,
      "README.md",
      18,
    ],
  ])(
    "opens an inline-code %s citation at its first line",
    (_label, markdown, name, path, line, column?: number) => {
      renderMarkdown(markdown, [path]);

      fireEvent.click(screen.getByRole("button", { name }));
      expect(openFile).toHaveBeenCalledWith(path, { line, ...(column ? { column } : {}) });
    },
  );

  it.each([
    ["relative colon", "docs/notes.md:21", "docs/notes.md", 21],
    ["absolute hash line", `${WORKSPACE}/docs/notes.md#L23`, "docs/notes.md", 23],
    ["home-relative line+column", "~/ws/docs/notes.md:24:9", "docs/notes.md", 24, 9],
    ["file URI hash line", `file://${WORKSPACE}/docs/notes.md#L25`, "docs/notes.md", 25],
  ])(
    "opens a markdown %s citation at its first line",
    (_label, href, path, line, column?: number) => {
      renderMarkdown(`[target](${href})`, [path]);

      fireEvent.click(screen.getByRole("button", { name: "target" }));
      expect(openFile).toHaveBeenCalledWith(path, { line, ...(column ? { column } : {}) });
    },
  );

  it("opens a path without a position as a plain open", () => {
    renderMarkdown("see `docs/notes.md` for detail", ["docs/notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "docs/notes.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
  });

  it.each(["docs/notes.md:0", "docs/notes.md#L0"])(
    "degrades an invalid zero position to a plain open: %s",
    (citation) => {
      renderMarkdown(`\`${citation}\``, ["docs/notes.md"]);
      fireEvent.click(screen.getByRole("button", { name: citation }));
      expect(openFile).toHaveBeenCalledWith("docs/notes.md");
    },
  );

  it.each([
    "docs/notes.md:abc",
    "docs/notes.md#heading",
    "docs/notes.md#Lx",
    "docs/notes.md?line=12",
  ])("leaves an unsupported suffix inert: %s", (citation) => {
    renderMarkdown(`\`${citation}\``, ["docs/notes.md"]);
    expect(screen.queryByRole("button", { name: citation })).toBeNull();
  });
});

// Agents cite a span of lines as `path:start-end` or `path#Lstart-Lend`; both
// must link and open the file with the whole range, not just its first line.
describe("cited line ranges", () => {
  const SCALA = "sql/core/SQLFunctionExpression.scala";

  it.each([
    ["colon", `${SCALA}:68-72`],
    ["hash", `${SCALA}#L68-L72`],
    ["absolute colon", `${WORKSPACE}/${SCALA}:68-72`],
  ])("opens an inline-code %s range with its first and last line", (_label, citation) => {
    renderMarkdown(`see \`${citation}\``, [SCALA]);

    fireEvent.click(screen.getByRole("button", { name: citation }));
    expect(openFile).toHaveBeenCalledWith(SCALA, { line: 68, endLine: 72 });
  });

  it.each([
    ["colon", "docs/notes.md:22-30"],
    ["hash", "docs/notes.md#L22-L30"],
    ["root basename colon", "notes.md:22-30"],
  ])("opens a markdown %s range with its first and last line", (_label, href) => {
    const path = href.startsWith("docs/") ? "docs/notes.md" : "notes.md";
    renderMarkdown(`[target](${href})`, [path]);

    expect(screen.queryByText(/\[blocked\]/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "target" }));
    expect(openFile).toHaveBeenCalledWith(path, { line: 22, endLine: 30 });
  });

  it("keeps a backwards range openable at its first line", () => {
    renderMarkdown("`docs/notes.md:30-22`", ["docs/notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "docs/notes.md:30-22" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md", { line: 30 });
  });
});

// A full path says little to the reader and makes replies verbose, so a file
// link shows just the file name (and cited position); the full path stays the
// link's accessible name and hover title, and is still what opens.
describe("file link labels", () => {
  it("labels an inline-code file link by its file name and position", () => {
    const citation = `${WORKSPACE}/sql/core/SQLFunctionExpression.scala:68-72`;
    renderMarkdown(`see \`${citation}\``, ["sql/core/SQLFunctionExpression.scala"]);

    const link = screen.getByRole("button", { name: citation });
    expect(link).toHaveTextContent(/^SQLFunctionExpression\.scala:68-72$/);
    expect(link).toHaveAttribute("title", citation);
  });

  it("leaves a bare file name and a non-openable path as written", () => {
    renderMarkdown("`README.md` and `docs/ghost.md`", ["README.md"]);

    const link = screen.getByRole("button", { name: "README.md" });
    expect(link).toHaveTextContent(/^README\.md$/);
    expect(link).not.toHaveAttribute("title");
    expect(screen.getByText("docs/ghost.md").tagName).toBe("CODE");
  });

  it("shortens markdown link text that spells out the linked path", () => {
    renderMarkdown("[docs/notes.md:12](docs/notes.md#L12)", ["docs/notes.md"]);

    const link = screen.getByRole("button", { name: "docs/notes.md:12" });
    expect(link).toHaveTextContent(/^notes\.md:12$/);
    expect(link).toHaveAttribute("title", "docs/notes.md#L12");
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("docs/notes.md", { line: 12 });
  });

  it("shortens a path label without a position on a link to a cited line", () => {
    renderMarkdown("[docs/notes.md](docs/notes.md#L12)", ["docs/notes.md"]);

    const link = screen.getByRole("button", { name: "docs/notes.md" });
    expect(link).toHaveTextContent(/^notes\.md$/);
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("docs/notes.md", { line: 12 });
  });

  it.each([
    ["a descriptive label", "[the migration notes](docs/notes.md)", "the migration notes"],
    ["a path to another file", "[docs/other.md](docs/notes.md)", "docs/other.md"],
    ["a same-named file elsewhere", "[src/a/notes.md](docs/notes.md)", "src/a/notes.md"],
    ["text citing another line", "[docs/notes.md:10](docs/notes.md#L50)", "docs/notes.md:10"],
    [
      "text citing another column",
      "[docs/notes.md:12:5](docs/notes.md#L12C9)",
      "docs/notes.md:12:5",
    ],
  ])("keeps %s as written", (_label, markdown, text) => {
    renderMarkdown(markdown, ["docs/notes.md"]);

    const link = screen.getByRole("button", { name: text });
    expect(link).toHaveTextContent(text);
    expect(link).not.toHaveAttribute("aria-label");
  });
});

// Files OUTSIDE the workspace root. The FileViewer and filesystem API open
// host-absolute paths (the files panel's browse-anywhere plumbing), so an
// agent-cited outside file must linkify once its existence is confirmed —
// before this, such links dropped to dead text that did nothing when
// clicked, and gave a touch user (no hover title) no feedback at all.
describe("links to files outside the workspace", () => {
  it("renders the absolute temporary-file link from the reported Codex output", async () => {
    const path = "/tmp/liteswap-search-OiTI1v/prod-recent-candidate-owner.md";
    fetchMock.mockResolvedValue(dirListing([path]));
    renderMarkdown(`[Investigation details](${path})`, [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "Investigation details" }));
    expect(openFile).toHaveBeenCalledWith(path);
  });

  it("linkifies an outside-workspace markdown link and opens it host-absolute", async () => {
    fetchMock.mockResolvedValue(dirListing(["/etc/hosts"]));
    renderMarkdown("[/etc/hosts](/etc/hosts)", [], FILE_VIEWER_WITH_SESSION);

    const link = await screen.findByRole("button", { name: "/etc/hosts" });
    // The existence check listed the ABSOLUTE parent via base=host — never a
    // leading %2F that a slash-merging proxy would collapse.
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("/filesystem/etc?");
    expect(url).toContain("base=host");

    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("/etc/hosts");
  });

  it("linkifies an outside-workspace inline-code path", async () => {
    fetchMock.mockResolvedValue(dirListing(["/etc/hosts"]));
    renderMarkdown("see `/etc/hosts` for the mapping", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "/etc/hosts" }));
    expect(openFile).toHaveBeenCalledWith("/etc/hosts");
  });

  it("resolves an outside-workspace home-relative path through the runner home", async () => {
    fetchMock.mockResolvedValue(dirListing(["/home/u/other/notes.md"]));
    renderMarkdown("[notes](~/other/notes.md)", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "notes" }));
    expect(openFile).toHaveBeenCalledWith("/home/u/other/notes.md");
  });
});

// A marked link that names no openable file. Silent inertness is only
// acceptable while the answer isn't known yet; once it is, the reference must
// explain itself when activated — on touch there is no hover title, so an
// inert span reads as "tapping does nothing".
describe("dead file links give feedback instead of a silent no-op", () => {
  it("explains a confirmed-missing link on click instead of doing nothing", async () => {
    // Parent listing exists but the file isn't in it → definitively absent.
    fetchMock.mockResolvedValue(dirListing(["/no/such/other.txt"]));
    renderMarkdown("[missing](/no/such/file.txt)", [], FILE_VIEWER_WITH_SESSION);

    const dead = await screen.findByRole("button", { name: "missing" });
    fireEvent.click(dead);
    expect(openFile).not.toHaveBeenCalled();
    expect(toastMock).toHaveBeenCalledTimes(1);
    expect(String(toastMock.mock.calls[0][0])).toContain("/no/such/file.txt");
  });

  it("explains on keyboard activation too", async () => {
    fetchMock.mockResolvedValue(dirListing([]));
    renderMarkdown("[missing](/no/such/file.txt)", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.keyDown(await screen.findByRole("button", { name: "missing" }), { key: "Enter" });
    expect(openFile).not.toHaveBeenCalled();
    expect(toastMock).toHaveBeenCalledTimes(1);
  });

  it("stays inert (no feedback affordance) while the check is in flight", () => {
    // Never resolves → the answer isn't known; claiming "can't open" now
    // would be wrong for a file that's about to be confirmed.
    fetchMock.mockReturnValue(new Promise<Response>(() => {}));
    renderMarkdown("[pending](/no/such/file.txt)", [], FILE_VIEWER_WITH_SESSION);

    expect(screen.queryByRole("button", { name: "pending" })).toBeNull();
    expect(screen.getByText("pending")).toBeInTheDocument();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("verifies and opens an explicit root-level file citation", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [{ name: "README.md", path: "README.md", type: "file", bytes: 5 }],
        has_more: false,
      }),
    );
    renderMarkdown("[README.md](README.md:12)", [], FILE_VIEWER_WITH_SESSION);

    const link = await screen.findByRole("button", { name: "README.md" });
    // The listing's hit verifies it, so it keeps the link colour.
    expect(link).not.toHaveAttribute("data-unverified");
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("README.md", { line: 12 });
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("stays inert when the parent listing errors — an error is not proof of absence", async () => {
    // A transient 500 (or gateway/network failure) must degrade to plain
    // text, not declare an otherwise-openable file permanently dead.
    fetchMock.mockResolvedValue(jsonResponse({ error: {} }, 500));
    renderMarkdown("[maybe](/outside/dir/file.txt)", [], FILE_VIEWER_WITH_SESSION);

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "maybe" })).toBeNull();
    expect(screen.getByText("maybe")).toBeInTheDocument();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("stays inert for an absolute link while the workspace root is still unknown", () => {
    // Until the environment metadata loads, inside/outside the workspace
    // can't be told apart. That window is "not verified yet", never "known
    // dead" — the link self-heals once the root arrives.
    renderMarkdown("[hosts](/etc/hosts)", [], {
      ...FILE_VIEWER_WITH_SESSION,
      workspaceRoot: null,
    });

    expect(screen.queryByRole("button", { name: "hosts" })).toBeNull();
    expect(screen.getByText("hosts")).toBeInTheDocument();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("explains a hard-rejected path without claiming it wasn't found", async () => {
    // Traversal segments are rejected by the resolver — the filesystem was
    // never searched — so the feedback must say the path doesn't resolve,
    // not assert the file is missing.
    renderMarkdown(`[trap](${WORKSPACE}/../../etc/hosts)`, [], FILE_VIEWER_WITH_SESSION);

    const dead = await screen.findByRole("button", { name: "trap" });
    fireEvent.click(dead);
    expect(openFile).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(toastMock).toHaveBeenCalledTimes(1);
    const message = String(toastMock.mock.calls[0][0]);
    expect(message).toContain("doesn't resolve");
    expect(message).not.toContain("wasn't found");
  });
});

describe("mention pills from tagged files", () => {
  it("opens the tagged file, without its line span, when the pill is clicked", () => {
    renderMarkdown(
      `see ${mentionPillMarkdown({ kind: "file", path: "src/a.ts" })} and ` +
        mentionPillMarkdown({ kind: "file", path: "src/b.ts:3-9" }),
      ["src/a.ts", "src/b.ts"],
    );
    const [whole, span] = screen.getAllByTestId("mention-pill");
    expect([whole.textContent, span.textContent]).toEqual(["@src/a.ts", "@src/b.ts:3-9"]);
    fireEvent.click(whole);
    expect(openFile).toHaveBeenLastCalledWith("src/a.ts");
    fireEvent.click(span);
    expect(openFile).toHaveBeenLastCalledWith("src/b.ts");
  });
});

describe("person mention pills", () => {
  it("uses the matcher's Unicode equivalence for role ambiguity without dropping distinct spellings", () => {
    renderMarkdown("@Writer @Wrıter @ß @ẞ @Σ @ς", [], FILE_VIEWER, "loading", {
      roleMentions: [
        { form: "Writer", label: "Writer", roleId: "writer" },
        { form: "Wrıter", label: "Wrıter", roleId: "other-writer" },
        { form: "ß", label: "ß", roleId: "one" },
        { form: "ẞ", label: "ẞ", roleId: "two" },
        { form: "Σ", label: "Σ", roleId: "three" },
        { form: "ς", label: "ς", roleId: "four" },
      ],
      personMentions: [
        { form: "wrıter", label: "Person" },
        { form: "ß", label: "Person" },
      ],
    });
    expect(screen.getAllByTestId("role-mention-pill").map((pill) => pill.textContent)).toEqual([
      "W@Writer",
      "W@Wrıter",
    ]);
    expect(screen.queryByTestId("person-mention-pill")).toBeNull();
    expect(document.body).toHaveTextContent("@ß @ẞ @Σ @ς");
  });

  it.each([undefined, [], ["https://github.com/example/repo/pull/12"]])(
    "keeps role chips in folded and expanded ticket activity with PR cache %j",
    (urls) => {
      renderMarkdown(
        `Ask @PR 12 about PR 12, not \\#12.\n\n${"Details. ".repeat(110)}\n\nThen @PR 12.`,
        [],
        FILE_VIEWER,
        "loading",
        {
          folded: true,
          roleMentions: [{ form: "PR 12", label: "PR 12", roleId: "engineer" }],
          linkedPullRequests: urls && { complete: true, urls },
        },
      );
      expect(screen.getAllByTestId("role-mention-pill")).toHaveLength(1);
      expect(screen.getByTestId("role-mention-pill")).toHaveTextContent("@PR 12");
      expect(screen.queryAllByRole("link").map((link) => link.getAttribute("href"))).toEqual(
        urls ?? [],
      );
      fireEvent.click(screen.getByRole("button", { name: "Show more" }));
      expect(screen.getAllByTestId("role-mention-pill")).toHaveLength(2);
      fireEvent.click(screen.getByRole("button", { name: "Show less" }));
      expect(screen.getAllByTestId("role-mention-pill")).toHaveLength(1);
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );

  it("uses the same safe matcher for role chips and keeps the role's avatar identity", () => {
    renderMarkdown(
      "Ask @OMNIGENT ENGINEER, @Omnigent Engineer Lead! @Build/Test-owner. @Ann Lee. @Unknown @Engineer " +
        "é@Omnigent Engineer @Omnigent Engineerño @Omnigent Engineer.other " +
        "`@Omnigent Engineer` ``@Omnigent Engineer``\n" +
        "~~~\n@Omnigent Engineer\n~~~\n" +
        "[linked @Omnigent Engineer](https://example.test) " +
        '[@Omnigent Engineer](#mention "omnigent-person-mention:0")',
      [],
      FILE_VIEWER,
      "loading",
      {
        roleMentions: [
          { form: "Omnigent Engineer", label: "Omnigent Engineer", roleId: "engineer" },
          { form: "Omnigent Engineer Lead", label: "Omnigent Engineer Lead", roleId: "lead" },
          { form: "Build/Test-owner", label: "Build/Test-owner", roleId: "builder" },
        ],
        personMentions: [{ form: "ann lee", label: "Ann Lee" }],
      },
    );
    const pills = screen.getAllByTestId("role-mention-pill");
    expect(pills).toHaveLength(3);
    expect(pills[2]).toHaveTextContent("@Build/Test-owner");
    expect(pills[0]).toHaveTextContent("@Omnigent Engineer");
    expect(pills[1]).toHaveTextContent("@Omnigent Engineer Lead");
    expect(pills[0].querySelector('[data-slot="avatar-fallback"]')).toHaveStyle({
      backgroundColor: userColor("engineer"),
    });
    expect(pills[0].closest("a")).toBeNull();
    expect(screen.getByTestId("person-mention-pill")).toHaveTextContent("@Ann Lee");
    expect(screen.getByRole("link", { name: "linked @Omnigent Engineer" })).toBeVisible();
    expect(screen.getByRole("link", { name: "@Omnigent Engineer" })).toBeVisible();
    expect(document.querySelectorAll("code")).toHaveLength(3);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps retired and ambiguous role forms plain without falling through to people or shorter roles", () => {
    renderMarkdown("@Engineer Lead, @Engineer! @Ann Lee. @Ann.", [], FILE_VIEWER, "loading", {
      roleMentions: [
        { form: "Engineer", label: "Engineer", roleId: "engineer" },
        { form: "Engineer Lead", label: "Engineer Lead", roleId: null },
        { form: "Ann Lee", label: "Ann Lee", roleId: null },
      ],
      personMentions: [
        { form: "ann lee", label: "Ann Lee" },
        { form: "ann", label: "Ann" },
      ],
    });
    expect(screen.getAllByTestId("role-mention-pill")).toHaveLength(1);
    expect(screen.getByTestId("role-mention-pill")).toHaveTextContent("@Engineer");
    expect(screen.getAllByTestId("person-mention-pill")).toHaveLength(1);
    expect(screen.getByTestId("person-mention-pill")).toHaveTextContent("@Ann");
    expect(document.body).toHaveTextContent("@Engineer Lead,");
    expect(document.body).toHaveTextContent("@Ann Lee.");
  });

  it("chips trusted plain text without changing code, links, URLs or authored markers", () => {
    const marker = '[@CEO](#mention "omnigent-mention:person:CEO")';
    const personMarker = '[@Ann Lee](#mention "omnigent-person-mention:Ann Lee")';
    renderMarkdown(
      "Ask @Ann Lee, not é@Ann Lee or @Ann Leeño. " +
        "`@Ann Lee` ``@Ann Lee``\n" +
        "~~~\n@Ann Lee\n~~~\n````\n@Ann Lee\n````\n" +
        "[linked @Ann Lee](https://example.test/@ann) " +
        `https://example.test/@ann ${marker} ${personMarker}`,
      [],
      FILE_VIEWER,
      "loading",
      { personMentions: [{ form: "ann lee", label: "Ann Lee" }] },
    );

    const [pill] = screen.getAllByTestId("person-mention-pill");
    expect(screen.getAllByTestId("person-mention-pill")).toHaveLength(1);
    expect(pill).toHaveTextContent("@Ann Lee");
    expect(pill).toHaveTextContent("AL");
    expect(pill.closest("a")).toBeNull();
    const rawCodeMentions = [...document.querySelectorAll("code")].filter((code) =>
      code.textContent?.includes("@Ann Lee"),
    );
    expect(rawCodeMentions).toHaveLength(4);
    rawCodeMentions.forEach((code) => expect(code).toHaveTextContent("@Ann Lee"));
    expect(screen.getByRole("link", { name: "linked @Ann Lee" })).toBeVisible();
    expect(screen.getByRole("link", { name: "@CEO" })).toBeVisible();
    expect(screen.getByRole("link", { name: "@Ann Lee" })).toBeVisible();
    expect(
      screen.queryByText("@CEO", { selector: '[data-testid="person-mention-pill"]' }),
    ).toBeNull();
  });

  it("leaves unknown identifier continuations plain beside a trusted short form", () => {
    renderMarkdown(
      "Ask @Ann. Then @ann.other, @ann.éclair, @ann-other, @ann+other, and @ann.lee@other.",
      [],
      FILE_VIEWER,
      "loading",
      {
        personMentions: [
          { form: "ann", label: "Ann" },
          { form: "ann.lee", label: "Ann Lee" },
        ],
      },
    );

    const [pill] = screen.getAllByTestId("person-mention-pill");
    expect(screen.getAllByTestId("person-mention-pill")).toHaveLength(1);
    expect(pill).toHaveTextContent("@Ann");
    expect(document.body).toHaveTextContent(
      "Then @ann.other, @ann.éclair, @ann-other, @ann+other, and @ann.lee@other.",
    );
  });

  it("uses trusted Unicode forms without requiring native randomUUID", () => {
    vi.stubGlobal("crypto", {
      getRandomValues: globalThis.crypto.getRandomValues.bind(globalThis.crypto),
    });
    renderMarkdown("Ask @ς.", [], FILE_VIEWER, "loading", {
      personMentions: [{ form: "σ", label: "Sigma" }],
    });

    expect(screen.getByTestId("person-mention-pill")).toHaveTextContent("@Sigma");
  });
});

describe("links to folders", () => {
  const openFolder = vi.fn();
  const FOLDER_VIEWER = { ...FILE_VIEWER_WITH_SESSION, openFolder };
  const FOLDER = `${WORKSPACE}/experimental/data/mobile-touch-targets`;

  function folderListing(): Response {
    return jsonResponse({
      object: "list",
      data: [
        {
          name: "mobile-touch-targets",
          path: "experimental/data/mobile-touch-targets",
          type: "directory",
          bytes: null,
        },
        { name: "summary.md", path: "experimental/data/summary.md", type: "file", bytes: 5 },
      ],
      has_more: false,
    });
  }

  beforeEach(() => openFolder.mockClear());

  it("opens a linked folder in the Files tree instead of claiming it wasn't found", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(`[mobile-touch-targets](${FOLDER})`, [], FOLDER_VIEWER);

    fireEvent.click(await screen.findByRole("button", { name: "mobile-touch-targets" }));
    expect(openFolder).toHaveBeenCalledWith(FOLDER);
    expect(openFile).not.toHaveBeenCalled();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("opens a workspace-relative folder link at its host-absolute location", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown("[targets](experimental/data/mobile-touch-targets)", [], FOLDER_VIEWER);

    fireEvent.click(await screen.findByRole("button", { name: "targets" }));
    expect(openFolder).toHaveBeenCalledWith(FOLDER);
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("opens a tagged folder's pill in the Files tree", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(
      mentionPillMarkdown({ kind: "file", path: "experimental/data/mobile-touch-targets/" }),
      [],
      FOLDER_VIEWER,
    );
    const pill = screen.getByTestId("mention-pill");
    expect(pill.textContent).toBe("@experimental/data/mobile-touch-targets/");
    // The pill is enabled once the existence check confirms it is a folder.
    await waitFor(() => expect(pill).not.toHaveAttribute("aria-disabled"));
    fireEvent.click(pill);
    expect(openFolder).toHaveBeenCalledWith(FOLDER);
    expect(openFile).not.toHaveBeenCalled();
  });

  it("leaves a folder as plain text where no Files tree can show it", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(
      `[summary](experimental/data/summary.md) and [mobile-touch-targets](${FOLDER})`,
      [],
      FILE_VIEWER_WITH_SESSION,
    );

    // The sibling file shares the parent listing, so once it opens the folder has been checked.
    fireEvent.click(await screen.findByRole("button", { name: "summary" }));
    expect(openFile).toHaveBeenCalledWith("experimental/data/summary.md");
    expect(screen.queryByRole("button", { name: "mobile-touch-targets" })).toBeNull();
    expect(screen.getByText("mobile-touch-targets")).toBeInTheDocument();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("opens a folder named like a video in the Files tree, not a player", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [{ name: "run.mp4", path: "recordings/run.mp4", type: "directory", bytes: null }],
        has_more: false,
      }),
    );
    renderMarkdown("[run](recordings/run.mp4)", [], FOLDER_VIEWER);

    fireEvent.click(await screen.findByRole("button", { name: "run" }));
    expect(openFolder).toHaveBeenCalledWith(`${WORKSPACE}/recordings/run.mp4`);
    expect(screen.queryByRole("button", { name: /Play video/ })).toBeNull();
    expect(document.querySelectorAll("video")).toHaveLength(0);
  });

  it("opens an inline-code folder path in the Files tree", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(
      "`experimental/data/summary.md` and `experimental/data/mobile-touch-targets`",
      [],
      FOLDER_VIEWER,
    );

    fireEvent.click(await screen.findByRole("button", { name: "experimental/data/summary.md" }));
    expect(openFile).toHaveBeenCalledWith("experimental/data/summary.md");
    fireEvent.click(
      await screen.findByRole("button", { name: "experimental/data/mobile-touch-targets" }),
    );
    expect(openFolder).toHaveBeenCalledWith(FOLDER);
    expect(toastMock).not.toHaveBeenCalled();
  });
});

// A file link carries no href, so neither the browser nor the desktop shell
// offers "Copy Link Address" for it. Its own menu copies the path it names,
// host-absolute so it still resolves when pasted into another session.
describe("copying a file link's path", () => {
  async function copyFromMenu(link: HTMLElement): Promise<void> {
    fireEvent.contextMenu(link);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
  }

  it.each([
    ["an absolute href", `${WORKSPACE}/docs/handoff.md`],
    ["a relative href", "docs/handoff.md"],
    ["a cited line", "docs/handoff.md:21"],
    ["a home-relative href", "~/ws/docs/handoff.md"],
  ])("copies the host-absolute path of a link with %s", async (_label, href) => {
    renderMarkdown(`[Handoff](${href})`, ["docs/handoff.md"]);

    await copyFromMenu(screen.getByRole("button", { name: "Handoff" }));
    expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/handoff.md`);
    expect(openFile).not.toHaveBeenCalled();
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Copied path"));
  });

  it("copies a relative path as written while the workspace root is unknown", async () => {
    renderMarkdown("[Handoff](docs/handoff.md)", ["docs/handoff.md"], {
      ...FILE_VIEWER,
      workspaceRoot: null,
    });

    await copyFromMenu(screen.getByRole("button", { name: "Handoff" }));
    expect(copyTextMock).toHaveBeenCalledWith("docs/handoff.md");
  });

  it("copies an unverified link's path", async () => {
    renderMarkdown("[ghost.md](docs/ghost.md)");

    await copyFromMenu(screen.getByText("ghost.md"));
    expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/ghost.md`);
  });

  it("copies a confirmed-missing link's path", async () => {
    fetchMock.mockResolvedValue(dirListing(["/no/such/other.txt"]));
    renderMarkdown("[missing](/no/such/file.txt)", [], FILE_VIEWER_WITH_SESSION);

    await copyFromMenu(await screen.findByRole("button", { name: "missing" }));
    expect(copyTextMock).toHaveBeenCalledWith("/no/such/file.txt");
  });

  it("copies an unresolvable path as written", async () => {
    renderMarkdown(`[trap](${WORKSPACE}/../../etc/hosts)`);

    await copyFromMenu(screen.getByRole("button", { name: "trap" }));
    expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/../../etc/hosts`);
  });

  it("reports a failed copy", async () => {
    copyTextMock.mockRejectedValue(new Error("denied"));
    renderMarkdown("[Handoff](docs/handoff.md)", ["docs/handoff.md"]);

    await copyFromMenu(screen.getByRole("button", { name: "Handoff" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn't copy the path"));
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("leaves the native menu on an external link", () => {
    renderMarkdown("[docs](https://example.com/page)");

    // fireEvent returns false when a handler called preventDefault.
    expect(fireEvent.contextMenu(screen.getByRole("link", { name: "docs" }))).toBe(true);
    expect(screen.queryByRole("menuitem")).toBeNull();
  });
});

describe("a file link's menu with the tabs sidebar", () => {
  const menuItems = () => screen.getAllByRole("menuitem").map((item) => item.textContent);

  it("keeps a link's menu when its text is inline code", async () => {
    renderMarkdown(
      "[`docs/handoff.md`](docs/handoff.md:21) and [`src/a.ts`](https://example.test/x)",
      ["docs/handoff.md"],
      FILE_VIEWER,
      TABS_SIDEBAR_SERVER,
    );
    // The code span shows the file's short label inside the link.
    fireEvent.contextMenu(screen.getByText("handoff.md"));
    await screen.findByRole("menuitem", { name: "Open file" });
    expect(menuItems()).toEqual(["Open file", "Copy path", "Copy relative path"]);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    // An external link's code text keeps the browser's own link menu.
    expect(fireEvent.contextMenu(screen.getByText("src/a.ts"))).toBe(true);
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("opens the cited line, and copies the full and the workspace path", async () => {
    renderMarkdown(
      "[Handoff](docs/handoff.md:21)",
      ["docs/handoff.md"],
      FILE_VIEWER,
      TABS_SIDEBAR_SERVER,
    );
    const link = screen.getByRole("button", { name: "Handoff" });

    fireEvent.contextMenu(link);
    const open = await screen.findByRole("menuitem", { name: "Open file" });
    // A viewer with no session has no link to copy.
    expect(menuItems()).toEqual(["Open file", "Copy path", "Copy relative path"]);
    fireEvent.click(open);
    expect(openFile).toHaveBeenCalledWith("docs/handoff.md", { line: 21 });

    fireEvent.contextMenu(link);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy relative path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith("docs/handoff.md"));

    fireEvent.contextMenu(link);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
    await waitFor(() =>
      expect(copyTextMock).toHaveBeenLastCalledWith(`${WORKSPACE}/docs/handoff.md`),
    );
  });

  it("offers one copy, of the workspace path, while the workspace location is unknown", async () => {
    renderMarkdown(
      "[Handoff](docs/handoff.md)",
      ["docs/handoff.md"],
      { ...FILE_VIEWER, workspaceRoot: null },
      TABS_SIDEBAR_SERVER,
    );
    fireEvent.contextMenu(screen.getByRole("button", { name: "Handoff" }));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Open file", "Copy path"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith("docs/handoff.md"));
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith("Copied relative path"));
  });

  it("offers no Open file for a link that can't open, and copies its full path", async () => {
    renderMarkdown(`[Handoff](${WORKSPACE}/docs/missing.md)`, [], FILE_VIEWER, TABS_SIDEBAR_SERVER);
    fireEvent.contextMenu(screen.getByText("Handoff"));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Copy path", "Copy relative path"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/missing.md`));
  });

  it("offers no Open file for a confirmed-missing link, and copies its path", async () => {
    // The session's listing of docs/ answers, without the file.
    fetchMock.mockResolvedValue(dirListing([`${WORKSPACE}/docs/other.md`]));
    renderMarkdown(
      `[missing](${WORKSPACE}/docs/gone.md)`,
      [],
      FILE_VIEWER_WITH_SESSION,
      TABS_SIDEBAR_SERVER,
    );

    fireEvent.contextMenu(await screen.findByRole("button", { name: "missing" }));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Copy path", "Copy relative path", "Copy link to file"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy relative path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith("docs/gone.md"));
    expect(openFile).not.toHaveBeenCalled();
  });

  it.each([
    ["climbs out of the workspace", `${WORKSPACE}/../../../etc/hosts`],
    ["climbs out from a relative path", "docs/../../secret.md"],
    ["starts at an unknown home", "~/notes.md"],
  ])("offers only Copy path, of the text as cited, for a path that %s", async (_label, href) => {
    renderMarkdown(
      `[Elsewhere](${href})`,
      [],
      { ...FILE_VIEWER_WITH_SESSION, workspaceHome: null },
      TABS_SIDEBAR_SERVER,
    );
    fireEvent.contextMenu(screen.getByText("Elsewhere"));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Copy path"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
    expect(copyTextMock.mock.calls[0][0]).toBe(href);
  });

  it("keeps a working Copy path where no host runs file actions, as on the approval page", async () => {
    renderMarkdown(
      "[Handoff](docs/handoff.md:21)",
      ["docs/handoff.md"],
      FILE_VIEWER,
      TABS_SIDEBAR_SERVER,
      {
        host: false,
      },
    );
    fireEvent.contextMenu(screen.getByRole("button", { name: "Handoff" }));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Copy path"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/handoff.md`));
  });

  it("keeps the single Copy path item without the tabs sidebar", async () => {
    renderMarkdown("[Handoff](docs/handoff.md:21)", ["docs/handoff.md"]);
    fireEvent.contextMenu(screen.getByRole("button", { name: "Handoff" }));
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(menuItems()).toEqual(["Copy path"]);
  });

  it.each(["local", "ssh"] as const)(
    "offers the shared link and editor actions for a workspace markdown link on a %s host",
    async (hostKind) => {
      editorHost[hostKind] = hostKind === "local" ? "local-host" : "dev-host.ssh";
      renderMarkdown(
        "[notes](docs/notes.md:12)",
        ["docs/notes.md"],
        {
          ...FILE_VIEWER_WITH_SESSION,
          sessionHostId: hostKind === "local" ? "local-host" : "remote-host",
        },
        TABS_SIDEBAR_SERVER,
      );
      const link = screen.getByRole("button", { name: "notes" });
      fireEvent.contextMenu(link);
      await screen.findByRole("menuitem", { name: "Copy link to file" });
      expect(menuItems()).toEqual([
        "Open file",
        "Copy path",
        "Copy relative path",
        "Copy link to file",
        "Open in VS Code",
        "Open in Cursor",
      ]);
      fireEvent.click(screen.getByRole("menuitem", { name: "Copy link to file" }));
      await waitFor(() =>
        expect(copyTextMock).toHaveBeenCalledWith(
          `${window.location.origin}/c/conv_1?file=docs%2Fnotes.md`,
        ),
      );
      fireEvent.contextMenu(link);
      fireEvent.click(await screen.findByRole("menuitem", { name: "Open in VS Code" }));
      expect(launchEditorLinkMock).toHaveBeenCalledWith(
        hostKind === "local"
          ? `vscode://file${WORKSPACE}/docs/notes.md`
          : `vscode://vscode-remote/ssh-remote+dev-host.ssh${WORKSPACE}/docs/notes.md:1:1`,
      );
    },
  );
});

describe("file path menus across chat output", () => {
  beforeEach(() => {
    // jsdom has no layout; the simulated text hit occupies these pointer coordinates.
    vi.spyOn(Range.prototype, "getClientRects").mockReturnValue([
      new DOMRect(20, 30, 20, 20),
    ] as unknown as DOMRectList);
  });

  // A markdown link keeps its file actions outside the workspace; inline code copies its path.
  it.each([
    ["markdown", false, ["Copy path", "Open in VS Code", "Open in Cursor"]],
    ["markdown", true, ["Open file", "Copy path", "Open in VS Code", "Open in Cursor"]],
    ["inline", false, ["Copy path"]],
    ["inline", true, ["Copy path"]],
  ] as const)(
    "menus an outside-workspace %s path (verified: %s)",
    async (surface, verified, items) => {
      const path = "/home/u/reviews/change-1/staging.toml";
      const citation = `${path}:12:4`;
      fetchMock.mockResolvedValue(verified ? dirListing([path]) : jsonResponse({ error: {} }, 500));
      editorHost.ssh = "dev-host.ssh";
      renderMarkdown(
        surface === "markdown" ? `[staging](${citation})` : `\`${citation}\``,
        [],
        { ...FILE_VIEWER_WITH_SESSION, sessionHostId: "remote-host" },
        TABS_SIDEBAR_SERVER,
      );
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());
      const reference = verified
        ? await screen.findByRole("button", { name: surface === "markdown" ? "staging" : citation })
        : screen.getByText(surface === "markdown" ? "staging" : citation);
      expect(openFile).not.toHaveBeenCalled();
      fireEvent.contextMenu(reference);
      await screen.findByRole("menuitem", { name: "Copy path" });
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(items);
      fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
      await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(path));
      expect(openFile).not.toHaveBeenCalled();
    },
  );

  it.each(["src/first.ts", "src/second.ts"])(
    "targets only %s in multiline rendered tool output",
    async (path) => {
      renderMarkdown("", [], FILE_VIEWER_WITH_SESSION, "loading", {
        content: (
          <TooltipProvider>
            <ToolCard
              name="lookup"
              arguments={{}}
              output={"src/first.ts\nsrc/second.ts"}
              state="output-available"
            />
          </TooltipProvider>
        ),
      });
      fireEvent.click(screen.getByRole("button", { name: "Lookup" }));
      await screen.findByText(path);
      Object.defineProperty(document, "caretPositionFromPoint", {
        configurable: true,
        value: () => ({ offsetNode: screen.getByText(path).firstChild!, offset: 5 }),
      });
      try {
        fireEvent.contextMenu(screen.getByText(path), { clientX: 30, clientY: 40 });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
        await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/${path}`));
        expect(openFile).not.toHaveBeenCalled();
      } finally {
        Reflect.deleteProperty(document, "caretPositionFromPoint");
      }
    },
  );

  it.each(["markdown", "inline"])(
    "offers only Copy path on a %s reference without the sidebar",
    async (surface) => {
      renderMarkdown(
        surface === "markdown" ? "[notes](docs/notes.md:12)" : "`docs/notes.md:12`",
        ["docs/notes.md"],
        FILE_VIEWER_WITH_SESSION,
      );
      const reference = screen.getByRole("button", {
        name: surface === "markdown" ? "notes" : "docs/notes.md:12",
      });
      fireEvent.contextMenu(reference);
      await screen.findByRole("menuitem", { name: "Copy path" });
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
        "Copy path",
      ]);
      fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
      await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`));
      expect(openFile).not.toHaveBeenCalled();
    },
  );

  it.each(["src/first.ts", "src/second.ts"])(
    "targets only %s when a <br> alone separates the paths",
    async (path) => {
      copyTextMock.mockClear();
      // A reply's raw <br> renders with no newline text beside it.
      renderMarkdown("Files src/first.ts<br>src/second.ts");
      const line = screen.getByText((_, element) => element?.tagName === "P");
      const textNode = Array.from(line.childNodes).find((child) =>
        child.textContent?.includes(path),
      )!;
      Object.defineProperty(document, "caretPositionFromPoint", {
        configurable: true,
        value: () => ({ offsetNode: textNode, offset: textNode.textContent!.indexOf(path) + 4 }),
      });
      try {
        fireEvent.contextMenu(line, { clientX: 30, clientY: 40 });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
        await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
        expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/${path}`);
      } finally {
        Reflect.deleteProperty(document, "caretPositionFromPoint");
      }
    },
  );

  it.each([
    ["x.txt", true],
    ["permission", false],
  ])("in a JSON error, the pointer on %s offers Copy path: %s", async (word, offers) => {
    copyTextMock.mockClear();
    renderMarkdown('{"error": "/home/u/x.txt: permission denied"}');
    const output = screen.getByText((_, element) => element?.tagName === "P");
    const { node: textNode, target } = textUnderPointer(output, word);
    Object.defineProperty(document, "caretPositionFromPoint", {
      configurable: true,
      value: () => ({ offsetNode: textNode, offset: textNode.textContent!.indexOf(word) + 1 }),
    });
    try {
      const opened = !fireEvent.contextMenu(target, { clientX: 30, clientY: 40 });
      expect(opened).toBe(offers);
      if (offers) {
        fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
        await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
        expect(copyTextMock).toHaveBeenCalledWith("/home/u/x.txt");
      }
    } finally {
      Reflect.deleteProperty(document, "caretPositionFromPoint");
    }
  });

  it.each([
    ["script.py", null],
    ["python3", "/usr/bin/python3"],
  ])("in a quoted JSON command, the pointer on %s copies %s", async (word, copied) => {
    copyTextMock.mockClear();
    renderMarkdown('{"command": "/usr/bin/python3 script.py"}');
    const output = screen.getByText((_, element) => element?.tagName === "P");
    const { node: textNode, target } = textUnderPointer(output, word);
    Object.defineProperty(document, "caretPositionFromPoint", {
      configurable: true,
      value: () => ({ offsetNode: textNode, offset: textNode.textContent!.indexOf(word) + 1 }),
    });
    try {
      expect(!fireEvent.contextMenu(target, { clientX: 30, clientY: 40 })).toBe(copied !== null);
      if (copied !== null) {
        fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
        await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
        expect(copyTextMock).toHaveBeenCalledWith(copied);
      }
    } finally {
      Reflect.deleteProperty(document, "caretPositionFromPoint");
    }
  });

  it.each(["/usr/bin/env python3", "/usr/bin/python3 script.py"])(
    "keeps the native menu on the inline-code command %s",
    (command) => {
      renderMarkdown(`Run \`${command}\` first`);
      expect(fireEvent.contextMenu(screen.getByText(command))).toBe(true);
      expect(screen.queryByRole("menu")).toBeNull();
    },
  );

  it("resolves a path across rendered text nodes with the range-based caret API", async () => {
    renderMarkdown("Created docs/**notes.md** successfully");
    const output = screen.getByText("notes.md");
    const caret = document.createRange();
    caret.setStart(output.firstChild!, 3);
    Object.defineProperty(document, "caretRangeFromPoint", {
      configurable: true,
      value: () => caret,
    });
    try {
      expect(fireEvent.contextMenu(output, { clientX: 30, clientY: 40 })).toBe(false);
      fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
      await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`));
    } finally {
      Reflect.deleteProperty(document, "caretRangeFromPoint");
    }
  });

  it("keeps the native menu when the pointer is outside the text", () => {
    renderMarkdown("Created docs/notes.md");
    const output = screen.getByText("Created docs/notes.md");
    const { node } = textUnderPointer(output, "notes");
    Object.defineProperty(document, "caretPositionFromPoint", {
      configurable: true,
      value: () => ({ offsetNode: node, offset: node.textContent!.indexOf("notes") + 2 }),
    });
    try {
      expect(fireEvent.contextMenu(output, { clientX: 500, clientY: 40 })).toBe(true);
      expect(screen.queryByRole("menu")).toBeNull();
    } finally {
      Reflect.deleteProperty(document, "caretPositionFromPoint");
    }
  });

  it.each(["and/or", "1/2", "acme/app", "/clear", "Node.js", "example.com", "e.g."])(
    "keeps the native menu on the prose word %s in output and inline code",
    (word) => {
      renderMarkdown(`Use ${word} here, or \`${word}\``);
      const output = screen.getByText((_, element) => element?.tagName === "P");
      const textNode = output.firstChild!;
      Object.defineProperty(document, "caretPositionFromPoint", {
        configurable: true,
        value: () => ({ offsetNode: textNode, offset: "Use ".length + 1 }),
      });
      try {
        expect(fireEvent.contextMenu(output, { clientX: 30, clientY: 40 })).toBe(true);
        fireEvent.contextMenu(screen.getByText(word, { selector: "code" }));
        expect(screen.queryByRole("menu")).toBeNull();
      } finally {
        Reflect.deleteProperty(document, "caretPositionFromPoint");
      }
    },
  );

  /** Select `node`'s text as the reader would, or as macOS does on a right-click. */
  function selectText(node: Node | null) {
    act(() => {
      document.getSelection()!.removeAllRanges();
      if (node) {
        const range = document.createRange();
        range.selectNodeContents(node);
        document.getSelection()!.addRange(range);
      }
    });
  }

  function rightPress(element: Element) {
    act(() => {
      fireEvent.pointerDown(element, { button: 2, clientX: 30, clientY: 40 });
    });
  }

  describe.each(["output", "inline code"] as const)("a right-click on a %s path", (surface) => {
    const markdown = surface === "output" ? "Created docs/notes.md" : "Edit `docs/notes.md` now";
    const target = () =>
      surface === "output"
        ? screen.getByText("Created docs/notes.md")
        : screen.getByText("docs/notes.md", { selector: "code" });

    beforeEach(() => {
      Object.defineProperty(document, "caretPositionFromPoint", {
        configurable: true,
        value: () => {
          const { node } = textUnderPointer(target(), "notes");
          return { offsetNode: node, offset: node.textContent!.indexOf("notes") + 1 };
        },
      });
    });
    afterEach(() => {
      selectText(null);
      Reflect.deleteProperty(document, "caretPositionFromPoint");
    });

    it("keeps the native menu over the reader's selection, so Copy copies it", () => {
      renderMarkdown(markdown);
      selectText(target().parentElement);
      rightPress(target());
      expect(fireEvent.contextMenu(target(), { clientX: 30, clientY: 40 })).toBe(true);
      expect(screen.queryByRole("menu")).toBeNull();
    });

    it("still offers Copy path when macOS selects the word under the right-click", async () => {
      renderMarkdown(markdown);
      rightPress(target());
      // macOS selects the clicked word after the press and before the menu opens.
      selectText(target().firstChild);
      expect(fireEvent.contextMenu(target(), { clientX: 30, clientY: 40 })).toBe(false);
      expect(await screen.findByRole("menuitem", { name: "Copy path" })).toBeVisible();
    });
  });

  it.each(["local", "ssh"] as const)(
    "offers only Copy path with a configured %s editor host",
    async (hostKind) => {
      editorHost[hostKind] = hostKind === "local" ? "local-host" : "dev-host.ssh";
      renderMarkdown("`docs/notes.md:12`", ["docs/notes.md"], {
        ...FILE_VIEWER,
        sessionHostId: hostKind === "local" ? "local-host" : "remote-host",
      });
      fireEvent.contextMenu(screen.getByRole("button", { name: "docs/notes.md:12" }));
      await screen.findByRole("menuitem", { name: "Copy path" });
      expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
        "Copy path",
      ]);
      fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
      await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`));
      expect(launchEditorLinkMock).not.toHaveBeenCalled();
      expect(openFile).not.toHaveBeenCalled();
    },
  );

  it("copies an unverified inline path while leaving non-path code alone", async () => {
    renderMarkdown("`docs/missing.md` and `git status` and `https://example.test/docs`");
    expect(fireEvent.contextMenu(screen.getByText("git status"))).toBe(true);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(fireEvent.contextMenu(screen.getByText("https://example.test/docs"))).toBe(true);
    fireEvent.contextMenu(screen.getByText("docs/missing.md"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/missing.md`));
  });

  it.each([
    ["README.md:3", `${WORKSPACE}/README.md`],
    [".gitignore", `${WORKSPACE}/.gitignore`],
  ])("copies the root-level inline path %s that no lookup confirms", async (text, copied) => {
    renderMarkdown(`See \`${text}\``);
    fireEvent.contextMenu(screen.getByText(text));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(copied));
  });

  it("keeps the native menu for inline code containing a URL", () => {
    const command = "/review:post https://example.test/project/pull/123";
    renderMarkdown(`\`${command}\``);
    const code = screen.getByText(command);
    Object.defineProperty(document, "caretPositionFromPoint", {
      configurable: true,
      value: () => ({ offsetNode: code.firstChild!, offset: 3 }),
    });
    try {
      expect(fireEvent.contextMenu(code, { clientX: 30, clientY: 40 })).toBe(true);
      expect(screen.queryByRole("menu")).toBeNull();
      expect(openFile).not.toHaveBeenCalled();
    } finally {
      Reflect.deleteProperty(document, "caretPositionFromPoint");
    }
  });

  it.each(["output", "tool heading"] as const)(
    "copies a %s path against the pending root while the environment loads",
    async (surface) => {
      copyTextMock.mockClear();
      const pending = { ...FILE_VIEWER, workspaceRoot: null, pendingWorkspaceRoot: WORKSPACE };
      if (surface === "output") {
        renderMarkdown("Created docs/notes.md", [], pending);
        const output = screen.getByText((_, element) => element?.tagName === "P");
        const { node, target } = textUnderPointer(output, "notes");
        Object.defineProperty(document, "caretPositionFromPoint", {
          configurable: true,
          value: () => ({ offsetNode: node, offset: node.textContent!.indexOf("notes") }),
        });
        try {
          fireEvent.contextMenu(target, { clientX: 30, clientY: 40 });
          fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
        } finally {
          Reflect.deleteProperty(document, "caretPositionFromPoint");
        }
      } else {
        renderMarkdown("", [], pending, "loading", {
          content: (
            <ToolCard
              name="Read"
              arguments={{ file_path: "docs/notes.md" }}
              output="file contents"
              state="output-available"
            />
          ),
        });
        fireEvent.contextMenu(screen.getByText("docs/notes.md"));
        fireEvent.click(await screen.findByRole("menuitem", { name: "Copy path" }));
      }
      await waitFor(() => expect(copyTextMock).toHaveBeenCalledTimes(1));
      expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`);
    },
  );

  it("offers only Copy path on a file-tool heading without expanding or opening it", async () => {
    editorHost.local = "local-host";
    renderMarkdown("", [], { ...FILE_VIEWER, sessionHostId: "local-host" }, "loading", {
      content: (
        <ToolCard
          name="Read"
          arguments={{ file_path: `${WORKSPACE}/docs/notes.md` }}
          output="file contents"
          state="output-available"
        />
      ),
    });
    const heading = screen.getByRole("link", { name: "docs/notes.md" });
    const trigger = screen.getByRole("button", { name: /Read/ });
    fireEvent.contextMenu(heading);
    await screen.findByRole("menuitem", { name: "Copy path" });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Copy path"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`));
    expect(launchEditorLinkMock).not.toHaveBeenCalled();
    expect(trigger).toHaveAttribute("data-state", "closed");
    expect(openFile).not.toHaveBeenCalled();
  });

  it.each(["chat", "tool result", "raw tool result", "diagnostic output"])(
    "copies the path under the pointer in %s",
    async (surface) => {
      const text =
        surface === "diagnostic output"
          ? "docs/notes.md:12:4:error"
          : "Created docs/notes.md:12 successfully";
      renderMarkdown(
        surface === "chat" ? text : "",
        ["docs/notes.md"],
        FILE_VIEWER_WITH_SESSION,
        "loading",
        {
          content:
            surface === "chat" ? undefined : (
              <ToolCard
                name="lookup"
                arguments={{}}
                output={surface === "tool result" ? JSON.stringify({ summary: text }) : text}
                state="output-available"
              />
            ),
        },
      );
      if (surface !== "chat") fireEvent.click(screen.getByRole("button", { name: "Lookup" }));
      const output =
        surface === "chat"
          ? screen.getByText((_, element) => element?.tagName === "P")
          : await screen.findByText(text);
      const { node, target } = textUnderPointer(output, "notes");
      Object.defineProperty(document, "caretPositionFromPoint", {
        configurable: true,
        value: () => ({ offsetNode: node, offset: node.textContent!.indexOf("notes") }),
      });
      try {
        expect(fireEvent.contextMenu(target, { clientX: 30, clientY: 40 })).toBe(false);
        await screen.findByRole("menuitem", { name: "Copy path" });
        expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
          "Copy path",
        ]);
        fireEvent.click(screen.getByRole("menuitem", { name: "Copy path" }));
        await waitFor(() =>
          expect(copyTextMock).toHaveBeenCalledWith(`${WORKSPACE}/docs/notes.md`),
        );
        expect(openFile).not.toHaveBeenCalled();
      } finally {
        Reflect.deleteProperty(document, "caretPositionFromPoint");
      }
    },
  );
});

describe("file references beyond backticks and links", () => {
  function listing(paths: string[]): Response {
    return jsonResponse({
      object: "list",
      data: paths.map((path) => ({ name: path.split("/").pop(), path, type: "file", bytes: 5 })),
      has_more: false,
    });
  }

  function routeFetch(listed: string[], found: string[] = []): void {
    fetchMock.mockImplementation(async (url: string) =>
      listing(url.includes("/search?") ? found : listed),
    );
  }

  it("links a bare prose path at its cited line, leaving the sentence punctuation", () => {
    renderMarkdown("I edited docs/notes.md:12.", ["docs/notes.md"]);

    const link = screen.getByRole("button", { name: "docs/notes.md:12" });
    expect(link.parentElement).toHaveTextContent("I edited docs/notes.md:12.");
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("docs/notes.md", { line: 12 });
  });

  it("links the longest stretch of a spaced prose path that names a file", async () => {
    routeFetch(["My Notes/plan final.md"]);
    renderMarkdown(
      `Saved ${WORKSPACE}/My Notes/plan final.md for review.`,
      [],
      FILE_VIEWER_WITH_SESSION,
    );

    const link = await screen.findByRole("button", { name: `${WORKSPACE}/My Notes/plan final.md` });
    expect(link.parentElement).toHaveTextContent(
      `Saved ${WORKSPACE}/My Notes/plan final.md for review.`,
    );
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("My Notes/plan final.md");
  });

  it("checks nothing for slash-words, fractions and routes in prose", () => {
    renderMarkdown(
      "Use pub/sub over ALB/NLB, 1/2 the time, then run /merge.",
      [],
      FILE_VIEWER_WITH_SESSION,
    );

    expect(fetchMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("leaves a path inside an external link's text to that link", () => {
    renderMarkdown("[docs/notes.md](https://example.com/notes)", ["docs/notes.md"]);

    expect(screen.getByRole("link", { name: "docs/notes.md" })).toHaveAttribute(
      "href",
      "https://example.com/notes",
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("finds a bare file name cited at a range below the working folder", async () => {
    routeFetch([], ["omnigent/cli_auth.py", "omnigent/other.py"]);
    renderMarkdown("`cli_auth.py:753-755`", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "cli_auth.py:753-755" }));
    expect(openFile).toHaveBeenCalledWith("omnigent/cli_auth.py", { line: 753, endLine: 755 });
  });

  it("opens inline code at the lines cited in a note right after it", () => {
    renderMarkdown("`session_import/openui.py` (lines 104–106)", ["session_import/openui.py"]);

    fireEvent.click(screen.getByRole("button", { name: "session_import/openui.py" }));
    expect(openFile).toHaveBeenCalledWith("session_import/openui.py", { line: 104, endLine: 106 });
  });

  it("opens a Codex angle-bracketed link to a path with spaces at its line", () => {
    renderMarkdown(`[My Report.md](<${WORKSPACE}/My Project/My Report.md:3>)`, [
      "My Project/My Report.md",
    ]);

    fireEvent.click(screen.getByRole("button", { name: "My Report.md" }));
    expect(openFile).toHaveBeenCalledWith("My Project/My Report.md", { line: 3 });
  });

  it("keeps a file name as plain code when several files share it", async () => {
    routeFetch([], ["omnigent/cli_auth.py", "a/index.ts", "b/index.ts"]);
    renderMarkdown("`index.ts:4` and `cli_auth.py:1`", [], FILE_VIEWER_WITH_SESSION);

    await screen.findByRole("button", { name: "cli_auth.py:1" });
    await settleQueries();
    expect(screen.getByText("index.ts:4").tagName).toBe("CODE");
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });
});

describe("a link to a changed file while the changed-files list loads", () => {
  it("waits for the list instead of searching the workspace", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const markdown = "[Line 100](src/citation_target.py:100)";
    const tree = (viewer: typeof FILE_VIEWER_WITH_SESSION & { changedPathsLoading: boolean }) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>{markdown}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    fetchMock.mockResolvedValue(jsonResponse({ object: "list", data: [], has_more: false }));
    const { rerender } = render(tree({ ...FILE_VIEWER_WITH_SESSION, changedPathsLoading: true }));
    await waitFor(() =>
      expect(client.getQueryState(["workspace-dir-listing", "conv_1", "src"])?.status).toBe(
        "success",
      ),
    );
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(1);

    changedPaths = ["src/citation_target.py"];
    rerender(tree({ ...FILE_VIEWER_WITH_SESSION, changedPathsLoading: false }));

    fireEvent.click(await screen.findByRole("button", { name: "Line 100" }));
    expect(openFile).toHaveBeenCalledWith("src/citation_target.py", { line: 100 });
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/search?"))).toBe(false);
  });
});

describe("references to files the agent writes", () => {
  const SPACED = "Architecture & Migration/2026-10-27-glue-federation-improvement-options.md";
  const PLAN = "accounts/acme/account-factory/research/2026-12-01-perf-skills-plan.md";
  const initialChat = useChatStore.getState();
  let workspaceFiles: string[] = [];
  let failListings = false;

  afterEach(() => {
    cleanup();
    conversationRegistry.clear();
    useChatStore.setState(initialChat, true);
  });

  function relativeListing(paths: string[]): Response {
    return jsonResponse({
      object: "list",
      data: paths.map((path) => ({ name: path.split("/").pop(), path, type: "file", bytes: 5 })),
      has_more: false,
    });
  }

  // Lists and searches `workspaceFiles`; a folder holding none of them is absent.
  function serveWorkspace(files: string[]): void {
    workspaceFiles = files;
    failListings = false;
    fetchMock.mockImplementation(async (url: string) => {
      const { pathname, searchParams } = new URL(url, "http://localhost");
      const route = pathname.split("/environments/default/")[1] ?? "";
      if (route === "search") {
        const name = searchParams.get("q");
        return relativeListing(workspaceFiles.filter((path) => path.split("/").pop() === name));
      }
      if (!route.startsWith("filesystem")) return jsonResponse({ detail: "Not Found" }, 404);
      if (failListings) return jsonResponse({ detail: "Internal Server Error" }, 500);
      const segment = decodeURIComponent(route.replace(/^filesystem\/?/, ""));
      const host = searchParams.get("base") === "host";
      const folder = host ? `/${segment}` : segment;
      const listed = workspaceFiles.filter(
        (path) => path.slice(0, Math.max(path.lastIndexOf("/"), 0)) === folder,
      );
      if (!listed.length) return jsonResponse({ detail: "Not Found" }, 404);
      return host ? dirListing(listed) : relativeListing(listed);
    });
  }

  function SessionPane() {
    useWorkspaceChangedFiles("conv_1");
    return null;
  }

  function renderReply(markdown: string): QueryClient {
    changedPaths = [];
    openFile.mockClear();
    useChatStore.setState({ conversationId: "conv_1", sessionStatus: "running" });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <SessionPane />
        <FileViewerContext.Provider value={FILE_VIEWER_WITH_SESSION}>
          <FilePathAwareMessageResponse>{markdown}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    return client;
  }

  it("opens inline code whose first folder has spaces and an ampersand", async () => {
    serveWorkspace([SPACED]);
    renderReply(`The doc is ready at \`${SPACED}\`.`);

    fireEvent.click(await screen.findByRole("button", { name: SPACED }));
    expect(openFile).toHaveBeenCalledWith(SPACED);
  });

  it("opens a path cited relative to a folder below the working folder", async () => {
    serveWorkspace([`notes/${PLAN}`, "notes/other.md"]);
    renderReply(`The plan is at \`${PLAN}\`.`);

    fireEvent.click(await screen.findByRole("button", { name: PLAN }));
    expect(openFile).toHaveBeenCalledWith(`notes/${PLAN}`);
  });

  it.each([
    ["below the working folder", PLAN, `notes/${PLAN}`],
    [
      "outside the workspace",
      "/tmp/lodge/notes/e8/344-review.md",
      "/tmp/lodge/notes/e8/344-review.md",
    ],
  ])(
    "opens a path cited before its file was written %s once the turn ends",
    async (_, cited, stored) => {
      serveWorkspace(["notes/other.md"]);
      renderReply(`I'll write it to \`${cited}\`.`);
      await settleQueries();
      expect(screen.queryByRole("button", { name: cited })).toBeNull();

      workspaceFiles = [...workspaceFiles, stored];
      await act(
        () =>
          new Promise<void>((resolve) => {
            setTimeout(resolve, 5);
          }),
      );
      expect(screen.queryByRole("button", { name: cited })).toBeNull();
      act(() => useChatStore.setState({ sessionStatus: "idle" }));

      fireEvent.click(await screen.findByRole("button", { name: cited }));
      expect(openFile).toHaveBeenCalledWith(stored);
    },
  );

  it("keeps a verified path clickable when a refresh of its folder fails", async () => {
    serveWorkspace(["docs/plan.md"]);
    const client = renderReply("See `docs/plan.md`.");
    await screen.findByRole("button", { name: "docs/plan.md" });

    failListings = true;
    await act(() => client.refetchQueries({ queryKey: ["workspace-dir-listing", "conv_1"] }));
    expect(client.getQueryState(["workspace-dir-listing", "conv_1", "docs"])?.status).toBe("error");
    await settleQueries();
    fireEvent.click(screen.getByRole("button", { name: "docs/plan.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/plan.md");
  });

  it("leaves a word of a missing spaced file name unlinked, but links a later path", async () => {
    serveWorkspace(["final.md", "docs/b.md"]);
    renderReply("See /home/u/missing/My final.md and docs/b.md.");

    await screen.findByRole("button", { name: "docs/b.md" });
    await settleQueries();
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });
});
