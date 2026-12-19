import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useContext, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { copyTextMock, downloadMock, revealMock } = vi.hoisted(() => ({
  copyTextMock: vi.fn(() => Promise.resolve()),
  downloadMock: vi.fn(() => Promise.resolve()),
  revealMock: vi.fn(),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
vi.mock("./RevealInFileManager", async (importOriginal) => {
  const actual = await importOriginal<typeof RevealInFileManagerModule>();
  return {
    ...actual,
    revealInFileManager: revealMock,
    revealLabel: (directory: boolean) => (directory ? "Open in Finder" : "Show in Finder"),
    useRevealTarget: function useRevealTarget(path: string | null) {
      const base = useContext(actual.RevealBaseContext);
      return path
        ? { hostId: "local", path: `/workspace/${[base, path].filter(Boolean).join("/")}` }
        : null;
    },
  };
});
vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<typeof FileContentModule>()),
  downloadWorkspaceFile: downloadMock,
}));

// Drive lazy-directory listings from a fixture so the tree's central
// `useWorkspaceDirectories` controller resolves nested lazy dirs without a
// network. `lazyChildren` maps a dir path to the entries the "runner" would
// return; the hook returns a Map only for the paths the tree currently asks
// for, so descending into a deeper level requires the shallower level's data
// to already be present — exactly the incremental-widening path.
const { lazyChildren, lazyErrors } = vi.hoisted(() => ({
  lazyChildren: new Map<string, unknown[]>(),
  lazyErrors: new Set<string>(),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceChangedFilesModule>()),
  useWorkspaceDirectories: (_c: string | undefined, dirPaths: string[]) => {
    const map = new Map();
    for (const p of dirPaths) {
      const errored = lazyErrors.has(p);
      map.set(p, {
        data: lazyChildren.get(p),
        isLoading: !errored && !lazyChildren.has(p),
        isError: errored,
      });
    }
    return map;
  },
}));
import { RunnerOfflineError, type WorkspaceFile } from "@/hooks/useWorkspaceChangedFiles";
import type * as WorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as FileContentModule from "@/hooks/useFileContent";
import type * as RevealInFileManagerModule from "./RevealInFileManager";
import userEvent from "@testing-library/user-event";
import {
  ROW_ACTION_SIZE_CLASS,
  ROW_META_SLOT_CLASS,
  ROW_STATUS_SLOT_CLASS,
} from "./fileStatusUtils";
import { buildTree, FolderTree } from "./FolderTree";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
beforeEach(() => copyTextMock.mockClear());

/** Render FolderTree (the "All" files tab) with defaults, overriding per test.
 *  Wrapped in a QueryClientProvider because rendered rows call
 *  `useWorkspaceDirectory` (a TanStack query) for lazy subdirectory loading. */
function renderTree(props: Partial<Parameters<typeof FolderTree>[0]> = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <FolderTree
        files={undefined}
        isLoading={false}
        isError={false}
        error={null}
        onFileSelect={vi.fn()}
        conversationId="conv_abc"
        showHidden={false}
        changedFiles={undefined}
        sort="alpha"
        {...props}
      />
    </QueryClientProvider>,
  );
}

function file(path: string, bytes = 10, modifiedAt: number | null = null): WorkspaceFile {
  return {
    bytes,
    modified_at: modifiedAt,
    name: path.split("/").at(-1) ?? path,
    path,
    type: "file",
  };
}

function dir(path: string, modifiedAt: number | null = null): WorkspaceFile {
  return {
    bytes: null,
    modified_at: modifiedAt,
    name: path.split("/").at(-1) ?? path,
    path,
    type: "directory",
  };
}

describe("buildTree", () => {
  it.each([true, false])(
    "keeps the first directory's lazy state and metadata (explicit first: %s)",
    (explicitFirst) => {
      const explicit = dir("parent", 100);
      const nested = file("parent/child.txt");
      const files = explicitFirst ? [explicit, nested] : [nested, explicit];
      files.push(dir("parent", 200));
      files.forEach(Object.freeze);
      Object.freeze(files);

      expect(buildTree(files)).toEqual([
        {
          type: "dir",
          name: "parent",
          path: "parent",
          children: [{ type: "file", name: "child.txt", file: nested }],
          ...(explicitFirst ? { modifiedAt: 100, lazy: true } : {}),
        },
      ]);
    },
  );

  it("keeps same-named directories under distinct parents, file collisions, and duplicate files", () => {
    const first = file("first/shared/child.txt");
    const second = file("second/shared/child.txt");
    const collision = file("first/shared");
    const files = [second, first, collision, collision, dir("__proto__"), dir("constructor")];
    const tree = buildTree(files);

    expect(tree.map((node) => node.name)).toEqual(["__proto__", "constructor", "first", "second"]);
    expect(tree[2]).toEqual({
      type: "dir",
      name: "first",
      path: "first",
      children: [
        {
          type: "dir",
          name: "shared",
          path: "first/shared",
          children: [{ type: "file", name: "child.txt", file: first }],
        },
        { type: "file", name: "shared", file: collision },
        { type: "file", name: "shared", file: collision },
      ],
    });
    expect(tree[3]).toEqual({
      type: "dir",
      name: "second",
      path: "second",
      children: [
        {
          type: "dir",
          name: "shared",
          path: "second/shared",
          children: [{ type: "file", name: "child.txt", file: second }],
        },
      ],
    });
  });

  it.each(
    ["explicit directories", "nested files", "mixed entries"].flatMap((layout) =>
      [128, 256, 512].map((count) => ({ layout, count })),
    ),
  )("bounds sibling lookup work as a wide tree grows: $layout ($count)", ({ layout, count }) => {
    const files = Array.from({ length: count }, (_, index) => {
      const path = `folder-${String(index).padStart(4, "0")}`;
      if (layout === "explicit directories") return [dir(path)];
      if (layout === "nested files") return [file(`${path}/child.txt`)];
      return [file(path), dir(path), file(`${path}/child.txt`)];
    }).flat();
    const originalFind = Array.prototype.find;
    let siblingVisits = 0;
    // Count predicate work, not elapsed time or the number of lookup calls.
    const find = vi.spyOn(Array.prototype, "find").mockImplementation(function (
      this: unknown[],
      predicate,
      thisArg,
    ) {
      return originalFind.call(this, (value, index, array) => {
        siblingVisits += 1;
        return predicate.call(thisArg, value, index, array);
      });
    });
    let tree: ReturnType<typeof buildTree>;
    try {
      tree = buildTree(files);
    } finally {
      find.mockRestore();
    }

    expect(tree).toHaveLength(layout === "mixed entries" ? count * 2 : count);
    expect(siblingVisits).toBeLessThanOrEqual(files.length * 8);
  });
});

describe("FolderTree runner-offline state", () => {
  it("shows the reconnect hint when the runner went offline (session failed)", () => {
    // With runnerWentOffline the "All" tab shows the same reconnect hint as
    // the Changed tab, not the generic "Failed to load".
    renderTree({ isError: true, error: new RunnerOfflineError(), runnerWentOffline: true });

    expect(screen.getByText(/agent is asleep/i)).toBeInTheDocument();
    expect(screen.getByText(/send a message in the chat to reconnect/i)).toBeInTheDocument();
    expect(screen.queryByText(/failed to load/i)).not.toBeInTheDocument();
  });

  it("shows the empty state (not the asleep hint) for a new session that hasn't started", () => {
    // A new session 503s while connecting but never went "failed" — show
    // the normal empty state, not the asleep alarm.
    renderTree({ isError: true, error: new RunnerOfflineError(), runnerWentOffline: false });

    expect(screen.getByText(/no files in workspace/i)).toBeInTheDocument();
    expect(screen.queryByText(/agent is asleep/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/failed to load/i)).not.toBeInTheDocument();
  });

  it("still shows the raw error for a non-runner-offline failure", () => {
    renderTree({ isError: true, error: new Error("500 Internal Server Error") });

    expect(screen.getByText(/failed to load: 500 internal server error/i)).toBeInTheDocument();
    expect(screen.queryByText(/agent is asleep/i)).not.toBeInTheDocument();
  });
});

describe("FolderTree row action paths", () => {
  it("joins a rerooted tree path once for menu actions and Info", async () => {
    const path = "src/same name # % ' Ω.ts";
    const onOpenInfo = vi.fn();
    renderTree({ files: [file(path)], browseLocation: "packages/app", onOpenInfo });

    fireEvent.contextMenu(screen.getByText("same name # % ' Ω.ts"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy relative path" }));
    expect(copyTextMock).toHaveBeenCalledWith(`packages/app/${path}`);

    fireEvent.contextMenu(screen.getByText("same name # % ' Ω.ts"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Download" }));
    expect(downloadMock).toHaveBeenCalledWith("conv_abc", `packages/app/${path}`);

    fireEvent.contextMenu(screen.getByText("same name # % ' Ω.ts"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "File info" }));
    expect(onOpenInfo).toHaveBeenCalledWith(
      expect.objectContaining({ path: `packages/app/${path}`, name: "same name # % ' Ω.ts" }),
      expect.any(HTMLElement),
    );
  });

  it("keeps duplicate search basenames distinct and copies absolute outside paths", async () => {
    const user = userEvent.setup();
    const sameName = "same # % ' Ω.txt";
    renderTree({
      files: [],
      searchQuery: "same",
      searchResults: [file(`left/${sameName}`), file(`right/${sameName}`)],
      browseLocation: "packages/app",
    });
    expect(screen.queryByRole("button", { name: /^More actions for/ })).not.toBeInTheDocument();
    const rightResult = screen.getByText(`right/${sameName}`);
    fireEvent.contextMenu(rightResult.closest('[data-slot="context-menu-trigger"]')!);
    await user.click(await screen.findByRole("menuitem", { name: "Copy relative path" }));
    expect(copyTextMock).toHaveBeenCalledWith(`packages/app/right/${sameName}`);

    cleanup();
    copyTextMock.mockClear();
    renderTree({ files: [file("deeper/report.txt")], browseLocation: "/tmp/outside" });
    fireEvent.click(screen.getByRole("button", { name: "Copy path: report.txt" }));
    expect(copyTextMock).toHaveBeenCalledWith("/tmp/outside/deeper/report.txt");
  });

  it("routes actions for same-named files at different depths to each full path", async () => {
    const user = userEvent.setup();
    const onOpenInfo = vi.fn();
    const paths = ["packages/app/a/x.ts", "packages/app/a/b/x.ts"];
    renderTree({
      files: [],
      searchQuery: "x.ts",
      searchResults: [file("a/x.ts", 11), file("a/b/x.ts", 22)],
      browseLocation: "packages/app",
      onOpenInfo,
    });
    const actionRows = ["a/x.ts", "a/b/x.ts"].map((relativePath) => {
      const label = screen.getByText(relativePath);
      const row = label.closest('[data-slot="context-menu-trigger"]');
      expect(row).not.toBeNull();
      return row as HTMLElement;
    });
    expect(actionRows).toHaveLength(2);

    const exerciseRow = async (index: number, path: string) => {
      const row = actionRows[index];
      expect(
        within(row).queryByRole("button", { name: /^More actions for/ }),
      ).not.toBeInTheDocument();
      fireEvent.contextMenu(row);
      await user.click(await screen.findByRole("menuitem", { name: "Copy relative path" }));
      expect(copyTextMock).toHaveBeenLastCalledWith(path);

      fireEvent.contextMenu(row);
      await user.click(await screen.findByRole("menuitem", { name: "Download" }));
      expect(downloadMock).toHaveBeenLastCalledWith("conv_abc", path);

      fireEvent.contextMenu(row);
      await user.click(await screen.findByRole("menuitem", { name: "File info" }));
      expect(onOpenInfo).toHaveBeenLastCalledWith(
        expect.objectContaining({ path, name: "x.ts" }),
        expect.any(HTMLElement),
      );

      fireEvent.contextMenu(row);
      await user.click(await screen.findByRole("menuitem", { name: "Show in Finder" }));
      expect(revealMock).toHaveBeenLastCalledWith({ hostId: "local", path: `/workspace/${path}` });
    };
    await exerciseRow(0, paths[0]);
    await exerciseRow(1, paths[1]);
  });
});

describe("FolderTree sorting", () => {
  it("groups directories ahead of files, then sorts files by name", () => {
    renderTree({
      files: [file("zzz.txt"), dir("mmm"), file("aaa.txt")],
      sort: "alpha",
    });
    const order = screen.getAllByText(/^(aaa\.txt|mmm\/|zzz\.txt)$/).map((el) => el.textContent);
    // Folder first (even though "mmm" sorts after "aaa"), then files by name.
    expect(order).toEqual(["mmm/", "aaa.txt", "zzz.txt"]);
  });

  it("sorts directories among themselves by last edited, still ahead of files", () => {
    renderTree({
      files: [dir("olddir", 100), file("recent.txt", 10, 200), dir("newdir", 300)],
      sort: "recent",
    });
    const order = screen
      .getAllByText(/^(olddir\/|newdir\/|recent\.txt)$/)
      .map((el) => el.textContent);
    // Directories first (newest among themselves), so the file trails even
    // though its mtime is newer than olddir's.
    expect(order).toEqual(["newdir/", "olddir/", "recent.txt"]);
  });

  it("sorts files by size (largest first), with directories grouped first", () => {
    renderTree({
      files: [file("small.txt", 5), file("big.txt", 500), dir("zdir"), file("mid.txt", 50)],
      sort: "size",
    });
    const order = screen
      .getAllByText(/^(zdir\/|big\.txt|mid\.txt|small\.txt)$/)
      .map((el) => el.textContent);
    expect(order).toEqual(["zdir/", "big.txt", "mid.txt", "small.txt"]);
  });

  it("sorts files by extension when sort is 'type'", () => {
    renderTree({
      files: [file("b.txt"), file("a.md"), file("c.js")],
      sort: "type",
    });
    const order = screen.getAllByText(/^(a\.md|b\.txt|c\.js)$/).map((el) => el.textContent);
    // Extensions sort ascending: js < md < txt.
    expect(order).toEqual(["c.js", "a.md", "b.txt"]);
  });
});

describe("FolderTree file size / download alignment", () => {
  it("overlays the download button on the file size so both share one slot", () => {
    // The size label and the hover download button must occupy the same
    // relative container: the size reserves the width and the button overlays
    // it (absolute inset-0), so the button appears exactly where the size was.
    renderTree({ files: [file("readme.md", 2048)] });

    const size = screen.getByText("2.0 KB");
    const slot = size.parentElement;
    expect(slot).toHaveClass("relative");
    expect(size).toHaveClass("text-sm");
    // Size hides on hover but keeps its width to avoid a layout shift.
    expect(size).toHaveClass("group-hover:invisible", "group-has-[:focus-visible]:invisible");

    const download = screen.getByRole("button", { name: /download readme\.md/i });
    // Button sits in an absolutely-positioned overlay inside the same slot.
    const overlay = download.closest("span.absolute") as HTMLElement | null;
    expect(overlay).not.toBeNull();
    expect(slot).toContainElement(overlay);
  });

  it("puts a folder's dirty dot and a file's status letter in one shared column", () => {
    // The two git-status markers must land in the same x down the tree. Each
    // sized to its own content instead put them ~4px apart: the dot had a
    // fixed 22px box while the letter was a variable-width badge centred on
    // itself. Both now centre in ROW_STATUS_SLOT_CLASS.
    renderTree({
      files: [dir("src"), file("app.ts")],
      changedFiles: [
        {
          path: "src/app.ts",
          name: "app.ts",
          status: "modified",
          bytes: 1,
          modified_at: null,
          lines_added: null,
          lines_removed: null,
        },
        {
          path: "app.ts",
          name: "app.ts",
          status: "created",
          bytes: 1,
          modified_at: null,
          lines_added: null,
          lines_removed: null,
        },
      ],
    });

    const dotSlot = screen.getByText("●").parentElement;
    const letterSlot = screen.getByTitle("Added").parentElement;
    for (const slot of [dotSlot, letterSlot]) {
      expect(slot).toHaveClass(ROW_STATUS_SLOT_CLASS);
      expect(slot).toHaveClass("justify-center");
    }
  });
});

describe("FolderTree trailing column", () => {
  it("suppresses browser list markers on virtualized file rows", () => {
    // Virtualized tree rows are no longer direct children of a <ul>, so the
    // file row's <li> must neutralize the browser's default bullet marker.
    renderTree({ files: [file("README.md")] });

    expect(screen.getByText("README.md").closest("li")).toHaveClass("list-none");
  });

  it("keeps folder and file actions in the fixed metadata column without a menu button", () => {
    // The size label is variable width ("985 B" vs "463 KB"). Letting it size
    // the column dragged the copy button, the download button and the status
    // marker to a different x on every row (~16px of measured drift). Every
    // row -- including folders, which show no size at all -- now renders the
    // same fixed slot, so those controls line up in one column.
    renderTree({ files: [file("tiny.txt", 985), file("huge.json", 474_000), dir("src")] });

    const copyButtons = screen.getAllByRole("button", { name: /^Copy (path|folder path):/ });
    expect(copyButtons).toHaveLength(3);
    expect(screen.queryByRole("button", { name: /^More actions for/ })).not.toBeInTheDocument();
    for (const button of copyButtons) {
      expect(button).toHaveAttribute("data-size", "icon-sm");
      // The copy button lives inside the fixed-width trailing column...
      const slot = button.closest(`.${ROW_META_SLOT_CLASS.replaceAll(" ", ".")}`);
      expect(slot, "every row's copy button must sit in the trailing column").not.toBeNull();
      // ...paired with the download button on its LEFT (copy is the rightmost
      // control), or with a spacer standing in for the download where there is
      // none (folders, deleted files) so the pair keeps one x on every row.
      const beside = button.previousElementSibling;
      expect(beside, "the copy button must be preceded by its pair").not.toBeNull();
      const isDownload = beside?.getAttribute("aria-label")?.startsWith("Download");
      const isReservedSpacer = beside?.classList.contains(ROW_ACTION_SIZE_CLASS);
      expect(
        isDownload || isReservedSpacer,
        "copy must sit immediately right of the download button (or its reserved footprint)",
      ).toBe(true);
    }
  });

  it("offers a copy button on directory rows, not just files", () => {
    // Directories are paths worth copying too. The row used to be a single
    // <button>, so a copy control could not be nested inside it at all --
    // hence the wrapper-div restructure.
    renderTree({ files: [dir("src")] });

    fireEvent.click(screen.getByRole("button", { name: "Copy folder path: src" }));

    expect(copyTextMock).toHaveBeenCalledWith("src");
  });
});

describe("FolderTree directory affordance", () => {
  it("shows the folder state at rest and swaps it for a directional chevron on hover", () => {
    renderTree({ files: [dir("src")], conversationId: "conv_folder_affordance" });

    const folderRow = screen.getByRole("button", { name: "src/" });
    const closedFolder = folderRow.querySelector(".lucide-folder");
    const chevron = folderRow.querySelector(".lucide-chevron-right");

    expect(closedFolder).not.toBeNull();
    expect(closedFolder?.parentElement).toHaveClass(
      "group-hover/folder:opacity-0",
      "group-focus-visible/folder:opacity-0",
    );
    expect(chevron).toHaveClass(
      "opacity-0",
      "group-hover/folder:opacity-100",
      "group-focus-visible/folder:opacity-100",
    );

    fireEvent.click(folderRow);

    expect(folderRow.querySelector(".lucide-folder-open")).not.toBeNull();
    expect(folderRow.querySelector(".lucide-chevron-right")).toHaveClass("rotate-90");
  });

  it("uses the interface body-text token for file and folder names", () => {
    renderTree({ files: [dir("src"), file("README.md")] });

    for (const label of [screen.getByText("src/"), screen.getByText("README.md")]) {
      expect(label).toHaveClass("text-ui");
      expect(label).not.toHaveClass("md:text-sm");
    }
    expect(screen.getByText("src/")).not.toHaveClass("font-mono");
    expect(screen.getByText("README.md")).not.toHaveClass("font-mono");
  });

  it("animates child rows before removing them on collapse", () => {
    vi.useFakeTimers();
    renderTree({
      files: [file("src/app.ts")],
      conversationId: "conv_folder_animation",
    });

    const folderRow = screen.getByRole("button", { name: "src/" });
    fireEvent.click(folderRow);

    expect(folderRow).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("app.ts").closest("[data-tree-motion]")).toHaveAttribute(
      "data-tree-motion",
      "exit",
    );

    act(() => vi.advanceTimersByTime(180));
    expect(screen.queryByText("app.ts")).toBeNull();

    fireEvent.click(folderRow);
    expect(screen.getByText("app.ts").closest("[data-tree-motion]")).toHaveAttribute(
      "data-tree-motion",
      "enter",
    );
  });
});

describe("FolderTree double-click navigation", () => {
  it("expands on single click and re-roots on double click", () => {
    const onNavigateDir = vi.fn();
    renderTree({ files: [dir("src"), file("README.md")], onNavigateDir });

    const folder = screen.getByRole("button", { name: "src/" });

    fireEvent.click(folder);
    expect(onNavigateDir).not.toHaveBeenCalled();

    fireEvent.doubleClick(folder);
    expect(onNavigateDir).toHaveBeenCalledWith("src");
  });

  it("passes a nested folder's relative path on double click", () => {
    const onNavigateDir = vi.fn();
    renderTree({ files: [file("src/components/Button.tsx")], onNavigateDir });

    fireEvent.doubleClick(screen.getByRole("button", { name: "components/" }));

    expect(onNavigateDir).toHaveBeenCalledWith("src/components");
  });
});

describe("FolderTree directory search results", () => {
  it("renders a matched directory as a folder row above matched files", () => {
    // The server-side search returns files AND directories; directories sort
    // first so a folder to open reads above the files sharing its name.
    renderTree({
      searchQuery: "src",
      searchResults: [file("src/main.py"), dir("src")],
    });

    const rows = screen.getAllByRole("listitem");
    // Folder row first (label carries the trailing slash), then the file.
    expect(rows[0]).toHaveTextContent("src/");
    expect(rows[1]).toHaveTextContent("src/main.py");
  });

  it("reveals the directory and exits search when a folder result is clicked", () => {
    // Clicking a folder in search behaves like clicking one in the tree: the
    // panel drops back to the tree (search cleared) with that folder expanded.
    const onExitSearch = vi.fn();
    const onFileSelect = vi.fn();
    renderTree({
      searchQuery: "src",
      searchResults: [dir("src/components")],
      onExitSearch,
      onFileSelect,
    });

    fireEvent.click(screen.getByRole("button", { name: /src\/components\// }));

    expect(onExitSearch).toHaveBeenCalledTimes(1);
    // A folder is not a file — it must not be opened in the viewer.
    expect(onFileSelect).not.toHaveBeenCalled();
  });

  it("scrolls to and flashes the revealed folder, expanding only its ancestors", async () => {
    // Search-mode is parent-controlled, so drive the whole flow through a
    // wrapper that clears searchQuery on exit — the way FilesPanel does. The
    // tree's own files show src/ containing sub/, so revealing "src/sub"
    // expands the ancestor (src) but leaves the target (sub) collapsed, then
    // scrolls it into view and flashes it.
    // jsdom leaves scrollTo undefined; the virtualizer's scrollToIndex calls
    // it, so define a no-op to keep the reveal effect from throwing.
    Object.defineProperty(Element.prototype, "scrollTo", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });
    lazyChildren.set("src", [dir("src/sub")]);

    function Harness() {
      const [query, setQuery] = useState("sub");
      return (
        <FolderTree
          files={[dir("src")]}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId="conv_reveal"
          showHidden={false}
          changedFiles={undefined}
          sort="alpha"
          searchQuery={query}
          searchResults={[dir("src/sub")]}
          onExitSearch={() => setQuery("")}
        />
      );
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <Harness />
      </QueryClientProvider>,
    );

    // Click the folder result → exit search, expand ancestors, reveal the row.
    fireEvent.click(screen.getByRole("button", { name: /src\/sub\// }));

    // The tree is back: the target row appears (ancestor src auto-expanded so
    // its lazy child sub/ renders) and carries the flash class while active.
    const subRow = await screen.findByRole("button", { name: "sub/" });
    const rowContainer = subRow.closest("div.group");
    expect(rowContainer).toHaveClass("animate-user-msg-flash");
    // The ancestor was auto-expanded (its lazy child rendered); the target
    // itself stays collapsed, like clicking a folder in the tree.
    expect(subRow).toHaveAttribute("aria-expanded", "false");
  });

  it("flashes a deep revealed folder once its ancestors' lazy levels resolve", async () => {
    // Reveal a deep target (a/b/target) whose ancestors' listings arrive in
    // separate lazy steps, so `flatRows` changes several times before the row
    // materializes. The scroll/flash effect re-runs on each change but is gated
    // (pendingRevealRef) to act once the row first appears — the highlight
    // lands on exactly the target and no other row.
    Object.defineProperty(Element.prototype, "scrollTo", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });
    lazyChildren.set("a", [dir("a/b")]);
    lazyChildren.set("a/b", [dir("a/b/target")]);

    function Harness() {
      const [query, setQuery] = useState("target");
      return (
        <FolderTree
          files={[dir("a")]}
          isLoading={false}
          isError={false}
          error={null}
          onFileSelect={vi.fn()}
          conversationId="conv_reveal_deep"
          showHidden={false}
          changedFiles={undefined}
          sort="alpha"
          searchQuery={query}
          searchResults={[dir("a/b/target")]}
          onExitSearch={() => setQuery("")}
        />
      );
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <Harness />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: /a\/b\/target\// }));

    // Wait for the deep row to materialize after both lazy levels resolve.
    const targetRow = await screen.findByRole("button", { name: "target/" });
    expect(targetRow.closest("div.group")).toHaveClass("animate-user-msg-flash");
    // Exactly one row flashes — the reveal doesn't smear the highlight across
    // ancestors as their levels land.
    expect(container.querySelectorAll(".animate-user-msg-flash")).toHaveLength(1);
  });
});

describe("FolderTree change-status overlay", () => {
  it("adds API-only created and deleted files to the tree with status badges", async () => {
    lazyChildren.clear();
    lazyChildren.set("src", [file("src/live.ts")]);
    renderTree({
      files: [dir("src")],
      conversationId: "conv_change_overlay",
      changedFiles: [
        {
          path: "new.ts",
          name: "new.ts",
          status: "created",
          bytes: 12,
          modified_at: null,
          lines_added: null,
          lines_removed: null,
        },
        {
          path: "src/gone.ts",
          name: "gone.ts",
          status: "deleted",
          bytes: null,
          modified_at: null,
          lines_added: null,
          lines_removed: null,
        },
      ],
    });

    expect(screen.getByText("new.ts")).toHaveClass("text-green-500");
    expect(screen.getByText("new.ts")).not.toHaveClass("font-semibold");
    expect(screen.getByTitle("Added")).toHaveTextContent("A");

    fireEvent.click(screen.getByRole("button", { name: "src/" }));
    const deleted = await screen.findByText("gone.ts");
    expect(deleted).toHaveClass("line-through");
    expect(deleted).not.toHaveClass("text-destructive");
    expect(deleted.closest("div.group")).toHaveClass("opacity-50");
    expect(screen.getByTitle("Deleted")).toHaveTextContent("D");
  });

  it.each(["tree", "search"])(
    "matches workspace changes to %s rows after re-rooting into a subfolder",
    async (view) => {
      const files = [file("app.ts", 2048, Math.floor(Date.now() / 1000) - 240)];
      renderTree({
        files,
        ...(view === "search" && { searchQuery: "app", searchResults: files }),
        browseLocation: "src",
        sort: "recent",
        changedFiles: [
          {
            path: "src/app.ts",
            name: "app.ts",
            status: "modified",
            bytes: null,
            modified_at: null,
            lines_added: 5,
            lines_removed: 2,
          },
        ],
      });

      expect(screen.getByText("app.ts").closest("span")).toHaveClass("text-amber-500");
      expect(screen.getByTitle("Modified")).toHaveTextContent("M");
      expect(screen.getByText("4m")).toBeInTheDocument();
      expect(screen.queryByText("2.0 KB")).not.toBeInTheDocument();

      fireEvent.focus(screen.getByRole("button", { name: /^app\.ts/ }));
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("src/app.ts");
      expect(tooltip).toHaveTextContent("Modified");
      expect(tooltip).toHaveTextContent("+5 −2");
      expect(tooltip).toHaveTextContent("2.0 KB");
    },
  );
});

describe("FolderTree nested lazy loading", () => {
  beforeEach(() => {
    lazyChildren.clear();
    lazyErrors.clear();
  });

  it("shows an error row when a lazy directory's listing fails", async () => {
    lazyErrors.add("src");
    renderTree({ files: [dir("src")], conversationId: "conv_lazy_error" });

    fireEvent.click(screen.getByRole("button", { name: "src/" }));

    expect(await screen.findByText("Failed to load this folder.")).toBeInTheDocument();
  });

  it("loads a deep lazy level on a restored multi-level expansion (no per-level clicks)", async () => {
    // Regression guard for B1. The bug only shows on RESTORE/RE-ROOT, where a
    // multi-level expansion is seeded at once rather than clicked open level by
    // level — interactive expansion masks it, because each click mutates
    // expandedPaths and re-runs the fetch-set computation anyway. Here we build
    // the expansion with clicks (which caches src + src/deep as expanded), then
    // REMOUNT: the fresh tree seeds both expanded paths from the cache in one
    // shot, and its fetch set starts from nothing. The controller must widen
    // past the first level on its own as src's listing lands, or src/deep never
    // fetches and renders as an empty folder. A fetch-set computation that
    // ignores freshly-arrived data resolves only src and leaves leaf.ts missing.
    const conversationId = "conv_restore_deep";
    lazyChildren.set("src", [dir("src/deep")]);
    lazyChildren.set("src/deep", [file("src/deep/leaf.ts", 42)]);

    const { unmount } = renderTree({ files: [dir("src")], conversationId });
    fireEvent.click(screen.getByRole("button", { name: "src/" }));
    fireEvent.click(await screen.findByRole("button", { name: "deep/" }));
    expect(await screen.findByText("leaf.ts")).toBeInTheDocument();

    // Restore: remount the same conversation. Expansion comes back from the
    // cache with no clicks; the deep level must fetch and render on its own.
    unmount();
    renderTree({ files: [dir("src")], conversationId });
    expect(await screen.findByText("leaf.ts")).toBeInTheDocument();
  });
});

describe("FolderTree default expansion on conversation switch", () => {
  const baseProps = {
    isLoading: false,
    isError: false,
    error: null,
    onFileSelect: vi.fn(),
    showHidden: false,
    changedFiles: undefined,
    sort: "alpha" as const,
  };

  it("seeds a switched-to conversation's expansion from its own files, not the previous one's", () => {
    // Regression guard: FolderTree isn't keyed by conversation, so a switch
    // re-renders the same instance and a layout effect seeds the new
    // conversation's default-expansion cache. The All-files query intentionally
    // drops cross-key placeholderData, so on a real switch `files` goes
    // undefined before the new conversation's list arrives — the effect must
    // early-return on that undefined frame and then seed defaults from the NEW
    // conversation's files. (A cross-key placeholder would instead leave the
    // previous conversation's files on screen under the new key, seeding it
    // with the wrong auto-expanded folders for the rest of the session.)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = (conversationId: string, files: WorkspaceFile[] | undefined) => (
      <QueryClientProvider client={client}>
        <FolderTree {...baseProps} conversationId={conversationId} files={files} />
      </QueryClientProvider>
    );

    // Conversation A: a nested file makes its intermediate dir auto-expand.
    const { rerender } = render(view("conv_A", [file("alpha/a.ts")]));
    expect(screen.getByText("a.ts")).toBeInTheDocument();

    // Switch to B: with no cross-key placeholder the files blank to undefined
    // first, then B's real files arrive.
    rerender(view("conv_B", undefined));
    rerender(view("conv_B", [file("beta/b.ts")]));

    // B auto-expands its OWN nested dir; A's folder is gone entirely.
    expect(screen.getByText("b.ts")).toBeInTheDocument();
    expect(screen.queryByText("a.ts")).toBeNull();
    expect(screen.getByRole("button", { name: "beta/" })).toHaveAttribute("aria-expanded", "true");
  });
});

describe("FolderTree truncated search", () => {
  it("says the scan stopped early instead of a flat no-match when results were truncated", () => {
    // A repo larger than the server's scan budget returns zero matches AND
    // truncated=true; presenting that as "No files match" told users a file
    // they could see on disk did not exist.
    renderTree({ searchQuery: "reyden", searchResults: [], searchTruncated: true });

    expect(screen.getByText(/No files match "reyden"/)).toHaveTextContent(
      "the search stopped early, so results may be incomplete",
    );
  });

  it("keeps the truncation note when every match is in a hidden directory", () => {
    // The hidden-only branch replaces the results list with a "show hidden"
    // prompt; a truncated scan still has to be distinguishable there.
    renderTree({
      searchQuery: "env",
      searchResults: [file(".env")],
      searchTruncated: true,
    });

    expect(screen.getByText(/in hidden directories/)).toHaveTextContent(
      "Search stopped early — results may be incomplete.",
    );
  });

  it("footnotes partial results when the scan was truncated", () => {
    renderTree({
      searchQuery: "main",
      searchResults: [file("src/main.py")],
      searchTruncated: true,
    });

    expect(screen.getByText("src/main.py")).toBeInTheDocument();
    expect(
      screen.getByText("Search stopped early — results may be incomplete."),
    ).toBeInTheDocument();
  });
});
