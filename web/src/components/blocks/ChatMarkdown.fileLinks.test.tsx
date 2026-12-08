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
import { FileViewerContext } from "@/shell/FileViewerContext";
import { FileActionHost } from "@/shell/fileCommands/FileActionHost";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { mentionPillMarkdown } from "@/lib/mentionPills";
import type * as RunnerHealth from "@/hooks/RunnerHealthProvider";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));

const { liveness } = vi.hoisted(() => ({
  liveness: {
    runner: undefined as boolean | undefined,
    host: undefined as boolean | null | undefined,
  },
}));
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealth>()),
  useSessionRunnerOnline: () => liveness.runner,
  useSessionHostOnline: () => liveness.host,
}));
import { showToast } from "@/components/ui/toast";

const { copyTextMock } = vi.hoisted(() => ({
  copyTextMock: vi.fn<(text: string) => Promise<void>>(),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
import { toast } from "sonner";

const toastMock = vi.mocked(showToast);
const fetchMock = vi.fn();

beforeEach(() => {
  liveness.runner = undefined;
  liveness.host = undefined;
  fetchMock.mockReset();
  toastMock.mockReset();
  copyTextMock.mockReset().mockResolvedValue(undefined);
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

/** Lets every in-flight fetch reach React Query and re-render, so a negative assertion is final. */
async function settleQueries(): Promise<void> {
  for (let tick = 0; tick < 5; tick += 1) {
    // Each tick must run after the previous one's re-render.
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
};

// Same shape, but with a live conversation id so the existence check can run
// (its query is disabled without one — exactly what the base fixture relies
// on to keep those tests network-free).
const FILE_VIEWER_WITH_SESSION = {
  ...FILE_VIEWER,
  conversationId: "conv_1",
};
const SAME_SESSION_VIEWER = { ...FILE_VIEWER_WITH_SESSION };

/** A server with the tabs sidebar on, whose window-wide host runs file actions. */
const TABS_SIDEBAR_SERVER = { features: { workspace_sidebar_v2: true } } as unknown as ServerInfo;

function renderMarkdown(
  markdown: string,
  changed: string[] = [],
  viewer: typeof FILE_VIEWER = FILE_VIEWER,
  serverInfo: ServerInfo | "loading" = "loading",
  // The window's file action host, as the app shell mounts it with the tabs sidebar.
  { host = serverInfo !== "loading" }: { host?: boolean } = {},
): void {
  changedPaths = changed;
  openFile.mockClear();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesContext.Provider value={serverInfo}>
        <FileViewerContext.Provider value={viewer}>
          {host && <FileActionHost />}
          <FilePathAwareMessageResponse>{markdown}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </CapabilitiesContext.Provider>
    </QueryClientProvider>,
  );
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

    fireEvent.click(await screen.findByRole("button", { name: "README.md" }));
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

  it.each([
    ["without a trailing slash", "experimental/data/mobile-touch-targets"],
    ["with a trailing slash", "experimental/data/mobile-touch-targets/"],
    ["absolute", `${FOLDER}/`],
  ])("opens an inline-code folder path %s in the Files tree", async (_label, folder) => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(`\`experimental/data/summary.md\` and \`${folder}\``, [], FOLDER_VIEWER);

    fireEvent.click(await screen.findByRole("button", { name: "experimental/data/summary.md" }));
    expect(openFile).toHaveBeenCalledWith("experimental/data/summary.md");
    fireEvent.click(await screen.findByRole("button", { name: folder }));
    expect(openFolder).toHaveBeenCalledWith(FOLDER);
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("keeps a trailing-slash inline-code path that names a file as plain code", async () => {
    fetchMock.mockResolvedValue(folderListing());
    renderMarkdown(
      "`experimental/data/summary.md/` and `experimental/data/summary.md`",
      [],
      FOLDER_VIEWER,
    );

    // The sibling shares the parent listing, so once it links the listing has answered.
    await screen.findByRole("button", { name: "experimental/data/summary.md" });
    expect(screen.getByText("experimental/data/summary.md/").tagName).toBe("CODE");
    expect(screen.getAllByRole("button")).toHaveLength(1);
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

  it.each([`${WORKSPACE}/../../etc/hosts`, "/", ".."])(
    "copies an unresolvable path as written: %s",
    async (href) => {
      renderMarkdown(`[trap](${href})`);

      await copyFromMenu(screen.getByText("trap"));
      expect(copyTextMock).toHaveBeenCalledWith(href);
    },
  );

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
});

// Shapes Claude Code and Codex write that only the shared parser recognizes:
// bare prose paths, paths relative to a folder other than the working folder,
// diff prefixes, parenthesized line notes, and angle-bracketed link targets.
describe("file references beyond backticks and links", () => {
  function listing(entries: { path: string; type?: "file" | "directory" }[]): Response {
    return jsonResponse({
      object: "list",
      data: entries.map(({ path, type = "file" }) => ({
        name: path.split("/").pop(),
        path,
        type,
        bytes: type === "file" ? 5 : null,
      })),
      has_more: false,
    });
  }

  /**
   * Answers searches with `found` and every directory listing with `listed`;
   * `searchPages` overrides the answer to a search for one file name.
   */
  function routeFetch(
    listed: string[],
    found: string[] = [],
    searchPages: Record<string, Response> = {},
  ): void {
    fetchMock.mockImplementation(async (url: string) => {
      if (!url.includes("/search?")) return listing(listed.map((path) => ({ path })));
      const name = new URL(url, "http://test").searchParams.get("q") ?? "";
      return searchPages[name] ?? listing(found.map((path) => ({ path })));
    });
  }

  it("links a bare prose path at its cited line, leaving the sentence punctuation", () => {
    renderMarkdown("I edited docs/notes.md:12.", ["docs/notes.md"]);

    const link = screen.getByRole("button", { name: "docs/notes.md:12" });
    expect(link.parentElement).toHaveTextContent("I edited docs/notes.md:12.");
    fireEvent.click(link);
    expect(openFile).toHaveBeenCalledWith("docs/notes.md", { line: 12 });
  });

  it("links a home-relative prose path", () => {
    renderMarkdown("Wrote ~/ws/docs/notes.md, then stopped.", ["docs/notes.md"]);

    fireEvent.click(screen.getByRole("button", { name: "~/ws/docs/notes.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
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

  it.each(["Architecture & Migration/plan.md", "docs/Design - Notes.md"])(
    "links inline code whose path has spaces and punctuation: %s",
    async (path) => {
      routeFetch([path]);
      renderMarkdown(`\`${path}\``, [], FILE_VIEWER_WITH_SESSION);

      fireEvent.click(await screen.findByRole("button", { name: path }));
      expect(openFile).toHaveBeenCalledWith(path);
    },
  );

  it("searches for a diff-prefixed prose path as inline code does", async () => {
    routeFetch([], ["pkg/src/x.ts"]);
    renderMarkdown("See b/src/x.ts now.", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "b/src/x.ts" }));
    expect(openFile).toHaveBeenCalledWith("pkg/src/x.ts");
  });

  it("re-checks nothing when a missing reference is mounted again", async () => {
    routeFetch([]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={FILE_VIEWER_WITH_SESSION}>
          <FilePathAwareMessageResponse>{"`docs/ghost.md`"}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const first = render(tree);
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/search?"))).toBe(true),
    );
    await settleQueries();
    first.unmount();
    const requests = fetchMock.mock.calls.length;

    // Scrolling a long transcript unmounts and remounts the same message.
    render(tree);
    await settleQueries();
    expect(fetchMock.mock.calls.length).toBe(requests);
  });

  it("finds a bare file name cited at a range below the working folder", async () => {
    routeFetch([], ["omnigent/cli_auth.py", "omnigent/other.py"]);
    renderMarkdown("`cli_auth.py:753-755`", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "cli_auth.py:753-755" }));
    expect(openFile).toHaveBeenCalledWith("omnigent/cli_auth.py", { line: 753, endLine: 755 });
  });

  it("finds a path written relative to a subfolder", async () => {
    routeFetch([], ["accounts/Example/Predictive Optimization/notes.md"]);
    renderMarkdown("`Predictive Optimization/notes.md`", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(
      await screen.findByRole("button", { name: "Predictive Optimization/notes.md" }),
    );
    expect(openFile).toHaveBeenCalledWith("accounts/Example/Predictive Optimization/notes.md");
  });

  it.each([
    ["several files share it", { has_more: false }, ["a/index.ts", "b/index.ts"]],
    ["a cut-short search found one", { truncated: true, has_more: false }, ["a/index.ts"]],
    ["a full page found one", { has_more: true }, ["a/index.ts"]],
  ])("keeps a file name as plain code when %s", async (_label, page, paths) => {
    const indexPage = jsonResponse({
      object: "list",
      data: paths.map((path) => ({ name: "index.ts", path, type: "file", bytes: 5 })),
      ...page,
    });
    routeFetch([], ["omnigent/cli_auth.py"], { "index.ts": indexPage });
    renderMarkdown("`index.ts:4` and `cli_auth.py:1`", [], FILE_VIEWER_WITH_SESSION);

    await screen.findByRole("button", { name: "cli_auth.py:1" });
    await settleQueries();
    expect(screen.getByText("index.ts:4").tagName).toBe("CODE");
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });

  it("explains nothing for a markdown link to a file name several files share", async () => {
    routeFetch([], ["a/index.ts", "b/index.ts"]);
    renderMarkdown("[index](index.ts:4)", [], FILE_VIEWER_WITH_SESSION);

    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/search?"))).toBe(true),
    );
    await settleQueries();
    expect(screen.queryByRole("button", { name: "index" })).toBeNull();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("links a prose file whose spaced extension would end in a folder", async () => {
    fetchMock.mockImplementation(async () =>
      listing([{ path: "a.md" }, { path: "docs", type: "directory" }]),
    );
    renderMarkdown("See ./a.md and docs/", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "./a.md" }));
    expect(openFile).toHaveBeenCalledWith("a.md");
  });

  it("opens an extensionless prose file at its cited line", () => {
    renderMarkdown("See Makefile:12.", ["Makefile"]);

    fireEvent.click(screen.getByRole("button", { name: "Makefile:12" }));
    expect(openFile).toHaveBeenCalledWith("Makefile", { line: 12 });
  });

  it("keeps a verified link while the runner is offline", async () => {
    fetchMock.mockResolvedValue(listing([{ path: "docs/notes.md" }]));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (viewer: typeof FILE_VIEWER_WITH_SESSION) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>{"[Notes](docs/notes.md)"}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree(FILE_VIEWER_WITH_SESSION));
    await screen.findByRole("button", { name: "Notes" });

    liveness.runner = false;
    liveness.host = false;
    // A new context value re-renders the link, as a liveness change does in the app.
    rerender(tree(SAME_SESSION_VIEWER));

    fireEvent.click(screen.getByRole("button", { name: "Notes" }));
    expect(openFile).toHaveBeenCalledWith("docs/notes.md");
  });

  it("opens a literal a/ path that exists before its changed diff-prefix fallback", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [{ name: "notes.md", path: "a/notes.md", type: "file", bytes: 5 }],
        has_more: false,
      }),
    );
    renderMarkdown("`a/notes.md`", ["notes.md"], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "a/notes.md" }));
    expect(openFile).toHaveBeenCalledWith("a/notes.md");
    expect(openFile).not.toHaveBeenCalledWith("notes.md");
  });

  it.each([
    ["both exist", ["a.md"]],
    ["the first is missing", []],
  ])("links a later prose path when %s", async (_label, rootFiles) => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url.includes("/filesystem?")) return listing(rootFiles.map((path) => ({ path })));
      if (url.includes("/filesystem/docs?")) return listing([{ path: "docs/b.md" }]);
      return listing([]);
    });
    renderMarkdown(`See ${WORKSPACE}/a.md and docs/b.md.`, [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "docs/b.md" }));
    expect(openFile).toHaveBeenCalledWith("docs/b.md");
    await settleQueries();
    expect(screen.queryAllByRole("button", { name: `${WORKSPACE}/a.md` })).toHaveLength(
      rootFiles.length,
    );
    expect(document.body).toHaveTextContent(`See ${WORKSPACE}/a.md and docs/b.md.`);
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

  it("opens a diff-prefixed path at its source-style line", () => {
    renderMarkdown("`b/server/index.js#L10`", ["server/index.js"]);

    fireEvent.click(screen.getByRole("button", { name: "b/server/index.js#L10" }));
    expect(openFile).toHaveBeenCalledWith("server/index.js", { line: 10 });
  });

  it("opens a path relative to the working folder's parent", async () => {
    fetchMock.mockResolvedValue(dirListing(["/home/u/other/notes.md"]));
    renderMarkdown("`../other/notes.md`", [], FILE_VIEWER_WITH_SESSION);

    fireEvent.click(await screen.findByRole("button", { name: "../other/notes.md" }));
    expect(openFile).toHaveBeenCalledWith("/home/u/other/notes.md");
  });
});

describe("a file written after an earlier mention", () => {
  it("re-checks a directory listed before the link rendered", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (messages: string[]) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={FILE_VIEWER_WITH_SESSION}>
          {messages.map((message) => (
            <FilePathAwareMessageResponse key={message}>{message}</FilePathAwareMessageResponse>
          ))}
        </FileViewerContext.Provider>
      </QueryClientProvider>
    );
    // The user's request lists the root before the agent has written the file.
    fetchMock.mockResolvedValue(dirListing([]));
    const { rerender } = render(tree(["Create report.md and link it."]));
    await waitFor(() =>
      expect(client.getQueryState(["workspace-dir-listing", "conv_1", ""])?.status).toBe("success"),
    );
    // The agent's reply renders strictly after that listing was fetched.
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 5);
        }),
    );

    fetchMock.mockResolvedValue(
      jsonResponse({
        object: "list",
        data: [{ name: "report.md", path: "report.md", type: "file", bytes: 5 }],
        has_more: false,
      }),
    );
    rerender(
      tree(["Create report.md and link it.", `Done: [report.md](file://${WORKSPACE}/report.md)`]),
    );

    const done = screen.getByText(/^Done:/);
    fireEvent.click(await within(done).findByRole("button", { name: "report.md" }));
    expect(openFile).toHaveBeenCalledWith("report.md");
    expect(toastMock).not.toHaveBeenCalled();
  });
});

describe("a link to a changed file while the changed-files list loads", () => {
  it("ignores a cached search result until the list loads", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["file-reference-search", "conv_1", "target.ts"], {
      files: [{ path: "other/src/target.ts", name: "target.ts", type: "file" }],
      truncated: false,
      hasMore: false,
      unavailable: false,
    });
    const tree = (viewer: typeof FILE_VIEWER_WITH_SESSION & { changedPathsLoading: boolean }) => (
      <QueryClientProvider client={client}>
        <FileViewerContext.Provider value={viewer}>
          <FilePathAwareMessageResponse>{"`src/target.ts`"}</FilePathAwareMessageResponse>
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
    await settleQueries();
    expect(screen.queryByRole("button")).toBeNull();

    changedPaths = ["src/target.ts"];
    rerender(tree({ ...FILE_VIEWER_WITH_SESSION, changedPathsLoading: false }));
    fireEvent.click(await screen.findByRole("button", { name: "src/target.ts" }));
    expect(openFile).toHaveBeenCalledWith("src/target.ts");
  });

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
    // The listing of src/ answers first and doesn't contain the file.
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
