import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { workspaceOpenCommands, type WorkspaceCommandFacts } from "@/shell/workspaceCommands/model";
import { HIDDEN, unavailableBecause } from "@/store/paletteCommands";

import { setOmnigentHostConfig } from "@/lib/host";
import { shortcutKeys } from "@/lib/shortcuts/registry";

import { NewTabPage, type NewTabRecent } from "./NewTabPage";

const baseFacts: WorkspaceCommandFacts = {
  openablePanels: [
    { tab: "files", label: "Files" },
    {
      tab: "changes",
      label: "Diffs",
      availability: unavailableBecause("This folder isn't a git repository."),
    },
    { tab: "github", label: "Pull Requests" },
    { tab: "subagents", label: "Agents" },
  ],
  browser: true,
  sideChat: true,
  shells: {
    declared: ["zsh", "bash"],
    defaultShell: "zsh",
    connect: "ready",
    launching: false,
    canEdit: true,
  },
  openPanels: [],
  boundChords: { shell: true, browser: true },
  fullScreen: null,
};

function renderPage({
  facts = baseFacts,
  textSearch = false,
  recents = undefined as readonly NewTabRecent[] | undefined,
  sandbox = undefined as Parameters<typeof NewTabPage>[0]["sandbox"],
  notice = undefined as ReactNode,
  commands = undefined as Parameters<typeof NewTabPage>[0]["commands"] | undefined,
  spaces = undefined as Parameters<typeof NewTabPage>[0]["spaces"],
} = {}) {
  const onOpenRecent = vi.fn();
  const onOpenPlace = vi.fn();
  const onRunCommand = vi.fn();
  const onTextSearch = vi.fn();
  const onDismiss = vi.fn();
  function Harness() {
    return (
      <NewTabPage
        commands={commands ?? workspaceOpenCommands(facts)}
        textSearch={textSearch}
        spaces={spaces}
        onTextSearch={onTextSearch}
        onOpenPlace={onOpenPlace}
        onRunCommand={onRunCommand}
        onDismiss={onDismiss}
        recents={recents}
        onOpenRecent={onOpenRecent}
        sandbox={sandbox}
        notice={notice}
      />
    );
  }
  render(
    <TooltipProvider>
      <Harness />
    </TooltipProvider>,
  );
  return {
    onOpenRecent,
    onOpenPlace,
    onRunCommand,
    onTextSearch,
    onDismiss,
  };
}

const manyShellFacts: WorkspaceCommandFacts = {
  ...baseFacts,
  shells: { ...baseFacts.shells!, declared: ["zsh", "bash", "fish", "nu", "sh"] },
};

const appList = () => screen.queryByRole("combobox", { name: "Open an app in this tab" });

afterEach(() => {
  cleanup();
  setOmnigentHostConfig({});
});

describe("NewTabPage", () => {
  it("focuses the filter and starts the default shell on Enter", async () => {
    const { onRunCommand } = renderPage();
    expect(appList()).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "shell", shell: "zsh" }),
    );
  });

  it("filters by typing and opens Files in the tab", async () => {
    const { onOpenPlace } = renderPage();
    await userEvent.keyboard("files{Enter}");
    expect(onOpenPlace).toHaveBeenCalledWith({ kind: "files" });
  });

  it("leaves hidden apps out entirely", () => {
    renderPage({
      facts: {
        ...baseFacts,
        openablePanels: [
          { tab: "files", label: "Files" },
          { tab: "changes", label: "Diffs", availability: HIDDEN },
        ],
      },
    });
    expect(screen.queryByRole("option", { name: /^Diffs/ })).toBeNull();
    expect(screen.queryByRole("option", { name: /^Search text/ })).toBeNull();
    expect(screen.getByRole("option", { name: /^Files/ })).toBeInTheDocument();
  });

  it("opens the workspace text search from Search text, with its shortcut, and leaves the tab", async () => {
    const { onTextSearch, onOpenPlace, onRunCommand } = renderPage({ textSearch: true });
    const row = screen.getByRole("option", { name: /^Search text/ });
    expect(row).not.toHaveAttribute("data-layout", "card");
    expect(row).toHaveTextContent(shortcutKeys("palette.text")!.join(""));
    await userEvent.click(row);
    expect(onTextSearch).toHaveBeenCalledTimes(1);
    expect(onOpenPlace).not.toHaveBeenCalled();
    expect(onRunCommand).not.toHaveBeenCalled();
  });

  it("shows the new-shell chord on the Terminal row", () => {
    renderPage();
    const terminal = screen.getByRole("option", { name: /^Terminal/ });
    expect(terminal).toHaveTextContent(shortcutKeys("terminal.new")!.join(""));
    cleanup();
    // Where the app's chords act on another session, the card shows none.
    renderPage({ facts: { ...baseFacts, boundChords: { shell: false, browser: false } } });
    expect(screen.getByRole("option", { name: /^Terminal/ })).not.toHaveTextContent(
      shortcutKeys("terminal.new")!.join(""),
    );
  });

  it("shows no shell rows until searched, including shells beyond the old limit", async () => {
    const { onRunCommand } = renderPage({ facts: manyShellFacts });
    expect(screen.queryByRole("option", { name: /^bash/ })).toBeNull();
    expect(screen.queryByRole("option", { name: /^shTerminal/ })).toBeNull();
    await userEvent.type(appList()!, "sh");
    expect(screen.getByRole("option", { name: /^shTerminal/ })).toBeInTheDocument();
    await userEvent.clear(appList()!);
    await userEvent.type(appList()!, "bash");
    await userEvent.click(screen.getByRole("option", { name: /^bash/ }));
    expect(onRunCommand).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "shell", shell: "bash" }),
    );
  });

  it("opens the menu without launching, and picks one shell", async () => {
    const { onRunCommand } = renderPage({ facts: manyShellFacts });
    const button = screen.getByRole("button", { name: "Choose another shell" });
    expect(button.closest('[role="option"]')).toBeNull();
    await userEvent.click(button);
    expect(onRunCommand).not.toHaveBeenCalled();
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "zsh (default)",
      "bash",
      "fish",
      "nu",
      "sh",
    ]);
    await userEvent.click(screen.getByRole("menuitem", { name: "fish" }));
    expect(onRunCommand).toHaveBeenCalledTimes(1);
    expect(onRunCommand).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "shell", shell: "fish" }),
    );
    expect(appList()).toHaveFocus();
  });

  it("opens the menu with Right Arrow and Escape returns focus without dismissing", async () => {
    const { onRunCommand, onDismiss } = renderPage();
    await userEvent.keyboard("{ArrowRight}");
    expect(screen.getByRole("menuitem", { name: "bash" })).toBeInTheDocument();
    expect(onRunCommand).not.toHaveBeenCalled();
    await userEvent.keyboard("{Escape}");
    expect(appList()).toHaveFocus();
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it("keeps the menu closed when Terminal comes back after going offline with it open", async () => {
    const page = (connect: "offline" | undefined) => (
      <TooltipProvider>
        <NewTabPage
          commands={workspaceOpenCommands(
            connect ? { ...baseFacts, shells: { ...baseFacts.shells!, connect } } : baseFacts,
          )}
          textSearch={false}
          onTextSearch={vi.fn()}
          onOpenPlace={vi.fn()}
          onRunCommand={vi.fn()}
        />
      </TooltipProvider>
    );
    const { rerender } = render(page(undefined));
    await userEvent.click(screen.getByRole("button", { name: "Choose another shell" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();
    rerender(page("offline"));
    expect(screen.queryByRole("menu")).toBeNull();
    rerender(page(undefined));
    expect(await screen.findByRole("button", { name: "Choose another shell" })).toBeInTheDocument();
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("navigates the menu using arrow keys", async () => {
    const { onRunCommand } = renderPage();
    await userEvent.keyboard("{ArrowRight}{ArrowDown}{ArrowDown}{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "shell", shell: "bash" }),
    );
  });

  it("hides the chevron for a single shell or a disabled terminal", () => {
    renderPage({ facts: { ...baseFacts, shells: { ...baseFacts.shells!, declared: ["zsh"] } } });
    expect(screen.queryByRole("button", { name: "Choose another shell" })).toBeNull();
    fireEvent.keyDown(appList()!, { key: "ArrowRight" });
    expect(screen.queryByRole("menu")).toBeNull();
    cleanup();
    renderPage({ facts: { ...baseFacts, shells: { ...baseFacts.shells!, connect: "offline" } } });
    expect(screen.queryByRole("button", { name: "Choose another shell" })).toBeNull();
  });

  it("leaves individually disabled shells disabled in the menu", async () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    const commands = workspaceOpenCommands(baseFacts).map((command) =>
      command.kind === "shell" && !command.isDefault
        ? { ...command, availability: unavailableBecause("Unavailable") }
        : command,
    );
    const { onRunCommand } = renderPage({ commands });
    await userEvent.click(screen.getByRole("button", { name: "Choose another shell" }));
    const bash = screen.getByRole("menuitem", { name: "bash" });
    expect(bash).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(bash);
    expect(onRunCommand).not.toHaveBeenCalled();
    expect(analytics).not.toHaveBeenCalled();
  });

  it("lets the best match take Enter after typing", async () => {
    const { onRunCommand } = renderPage();
    await userEvent.keyboard("{ArrowDown}zsh{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "shell", shell: "zsh" }),
    );
  });

  it("dismisses from the app list with Escape", async () => {
    const { onDismiss } = renderPage();
    await userEvent.keyboard("{Escape}");
    expect(onDismiss).toHaveBeenCalled();
  });

  it("opens a blank browser page and a side-chat draft", async () => {
    const { onOpenPlace } = renderPage();
    await userEvent.click(screen.getByRole("option", { name: /^Browser/ }));
    await userEvent.click(screen.getByRole("option", { name: /^Side chat/ }));
    expect(onOpenPlace.mock.calls).toEqual([[{ kind: "web" }], [{ kind: "chat" }]]);
  });
});

describe("NewTabPage sections", () => {
  const recents: NewTabRecent[] = [
    { identity: "files:src/app.ts", label: "app.ts", description: "src", icon: null },
    { identity: "pulls", label: "Pull Requests", icon: null },
  ];
  const groups = () => screen.queryAllByRole("group");
  const headings = () =>
    groups().map(
      (group) => document.getElementById(group.getAttribute("aria-labelledby") ?? "")?.textContent,
    );
  const labelsIn = (group: HTMLElement) =>
    Array.from(group.querySelectorAll("[role=option] [data-slot=quick-pick-label]")).map(
      (label) => label.textContent,
    );

  it("lists the app cards, then the other apps, then recent places", () => {
    renderPage({ recents });
    expect(headings()).toEqual(["Apps", "More", "Recent"]);
    const options = screen.getAllByRole("option");
    expect(options[0]).toHaveTextContent("Terminal");
    expect(options.at(-1)).toHaveTextContent("Pull Requests");
    expect(labelsIn(groups()[0]!)).toEqual([
      "Terminal",
      "Side chat",
      "Diffs",
      "Files",
      "Pull Requests",
      "Browser",
    ]);
    const cards = Array.from(document.querySelectorAll("[data-layout=card]")).map(
      (card) => card.querySelector("[data-slot=quick-pick-label]")?.textContent,
    );
    expect(cards).toEqual(["Terminal", "Side chat", "Diffs", "Files", "Pull Requests", "Browser"]);
    expect(screen.getAllByRole("option", { name: /^Pull Requests/ })[0]).toHaveTextContent(
      "Review the pull requests for this workspace",
    );
    expect(screen.getByRole("option", { name: /^Side chat/ })).toHaveTextContent(
      "Ask a quick question on the side",
    );
    expect(screen.getByRole("option", { name: /^Files/ })).toHaveTextContent(
      "Browse and open the workspace's files",
    );
    expect(labelsIn(groups()[1]!)).toEqual(["Agents"]);
  });

  it("gives Agents the last card where there's no desktop browser, such as on the web", () => {
    renderPage({ facts: { ...baseFacts, browser: false, chromeBrowser: { available: true } } });
    expect(labelsIn(groups()[0]!).at(-1)).toBe("Agents");
    expect(labelsIn(groups()[0]!)).toHaveLength(6);
    expect(labelsIn(groups()[1]!)).toEqual(["Chrome browser"]);
  });

  it("tiles row icons and makes app hints searchable without replacing space details", async () => {
    renderPage({
      facts: {
        ...baseFacts,
        openablePanels: [...baseFacts.openablePanels, { tab: "tasks", label: "Tasks" }],
        chromeBrowser: { available: true },
      },
      textSearch: true,
      spaces: [{ label: "Space" }, { id: "board", label: "Board", detail: "Hidden" }],
      recents: [{ identity: "files:a", label: "recent", icon: <svg /> }],
    });
    expect(screen.getByRole("option", { name: /^Space/ })).toHaveTextContent(
      "Build a small app beside the chat",
    );
    expect(screen.getByRole("option", { name: /^Board/ })).toHaveTextContent("Hidden");
    expect(screen.getByRole("option", { name: /^Agents/ })).toHaveTextContent(
      "See agents working on this session",
    );
    expect(screen.getByRole("option", { name: /^Tasks/ })).toHaveTextContent(
      "Follow this session's tasks",
    );
    expect(screen.getByRole("option", { name: /^Chrome browser/ })).toHaveTextContent(
      "Use Chrome from this session's host",
    );
    expect(screen.getByRole("option", { name: /^Search text/ })).toHaveTextContent(
      "Find text in the workspace's files",
    );
    for (const name of [/^Agents/, /^Search text/, /^recent/]) {
      expect(screen.getByRole("option", { name }).querySelector("svg")?.parentElement).toHaveClass(
        "size-7",
        "rounded-md",
        "bg-muted",
      );
    }
    await userEvent.type(appList()!, "web page");
    expect(screen.getByRole("option", { name: /^Browser/ })).toHaveTextContent("Open a web page");
  });

  it("shows a recent pull request's number at the trailing edge and finds it by author", async () => {
    const { onOpenRecent } = renderPage({
      recents: [
        {
          identity: "pull:https://github.com/acme/widgets/pull/338",
          label: "Show who wrote each review comment",
          description: "jane-doe · acme/widgets",
          detail: "#338",
          keywords: ["jane-doe", "acme/widgets", "#338", "338"],
          icon: null,
        },
      ],
    });
    const row = screen.getByRole("option", { name: /Show who wrote each review comment/ });
    expect(row).toHaveTextContent("jane-doe · acme/widgets");
    expect(row).toHaveTextContent("#338");
    await userEvent.type(appList()!, "jane");
    await userEvent.keyboard("{Enter}");
    expect(onOpenRecent).toHaveBeenCalledWith("pull:https://github.com/acme/widgets/pull/338");
  });

  it("shows the page's notice while a stopped sandbox resumes, and leaves the Terminal row a choice", () => {
    renderPage({ sandbox: "resuming", notice: <p>Resuming sandbox…</p> });
    expect(screen.getByText("Resuming sandbox…")).toBeInTheDocument();
    // Still a choice: the shell starts as the sandbox comes back.
    expect(screen.getByRole("option", { name: /^Terminal/ })).not.toHaveAttribute("aria-disabled");
  });

  it("hides Recent when there's nothing to go back to, and starts on the first card", () => {
    renderPage({ recents: [] });
    expect(headings()).toEqual(["Apps", "More"]);
    const input = appList()!;
    const active = document.getElementById(input.getAttribute("aria-activedescendant") ?? "");
    expect(active).toHaveTextContent("Terminal");
  });

  it("goes to a recent place when clicked, by its identity", async () => {
    const { onOpenRecent } = renderPage({ recents });
    await userEvent.click(screen.getByRole("option", { name: /^app\.ts/ }));
    expect(onOpenRecent).toHaveBeenCalledWith("files:src/app.ts");
  });

  it("filters apps and recent places together, and says when nothing matches", async () => {
    renderPage({ recents });
    await userEvent.type(appList()!, "pull");
    const labels = screen
      .getAllByRole("option")
      .map((option) => option.querySelector("[data-slot=quick-pick-label]")?.textContent);
    expect(labels).toEqual(expect.arrayContaining(["Pull Requests"]));
    await userEvent.clear(appList()!);
    await userEvent.type(appList()!, "zzzz");
    expect(screen.getAllByText("No app or recent place matches.").length).toBeGreaterThan(0);
  });

  it("puts an exact app first, above a recent place that only starts with its name, and Enter opens it", async () => {
    const { onOpenRecent, onRunCommand } = renderPage({
      recents: [
        { identity: "files:notes/Terminal notes.md", label: "Terminal notes.md", icon: null },
      ],
    });
    await userEvent.type(appList()!, "Terminal");
    const labels = screen
      .getAllByRole("option")
      .map((option) => option.querySelector("[data-slot=quick-pick-label]")?.textContent);
    expect(labels[0]).toBe("Terminal");
    expect(labels).toContain("Terminal notes.md");
    await userEvent.keyboard("{Enter}");
    expect(onRunCommand).toHaveBeenCalledWith(expect.objectContaining({ kind: "shell" }));
    expect(onOpenRecent).not.toHaveBeenCalled();
  });

  it("ranks across sections, so a recent place matching the query exactly comes before an app that only starts with it", async () => {
    const { onOpenRecent } = renderPage({
      recents: [{ identity: "files:docs/pull", label: "pull", icon: null }],
    });
    await userEvent.type(appList()!, "pull");
    const labels = screen
      .getAllByRole("option")
      .map((option) => option.querySelector("[data-slot=quick-pick-label]")?.textContent);
    expect(labels.slice(0, 2)).toEqual(["pull", "Pull Requests"]);
    await userEvent.keyboard("{Enter}");
    expect(onOpenRecent).toHaveBeenCalledWith("files:docs/pull");
  });

  it("goes to a recent place that is the best match for the query", async () => {
    const { onOpenRecent } = renderPage({ recents });
    await userEvent.type(appList()!, "app.ts");
    await userEvent.keyboard("{Enter}");
    expect(onOpenRecent).toHaveBeenCalledWith("files:src/app.ts");
  });

  it("shows a disabled app's reason on its card, skips it with the arrows and doesn't open it", async () => {
    const { onOpenPlace } = renderPage({ recents: [] });
    expect(screen.getByRole("option", { name: /^Diffs/ })).toHaveTextContent(
      "This folder isn't a git repository.",
    );
    // Terminal → Side chat → (Diffs is disabled) → Files.
    await userEvent.keyboard("{ArrowDown}{ArrowDown}");
    const input = appList()!;
    const active = document.getElementById(input.getAttribute("aria-activedescendant") ?? "");
    expect(active).toHaveTextContent("Files");

    await userEvent.click(
      screen.getByRole("option", { name: /Diffs.*This folder isn't a git repository/ }),
    );
    expect(onOpenPlace).not.toHaveBeenCalled();
  });
});

describe("New tab analytics", () => {
  it("records only accepted picks with bounded IDs", async () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    const { onRunCommand } = renderPage({
      recents: [{ identity: "files:private/path", label: "private", icon: <span /> }],
      spaces: [{ id: "private-id", label: "Board" }],
    });
    await userEvent.click(screen.getByRole("option", { name: /^Diffs/ }));
    expect(analytics).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("option", { name: /^Files/ }));
    await userEvent.click(screen.getByRole("option", { name: /^Board/ }));
    await userEvent.click(screen.getByRole("option", { name: /^private/ }));
    await userEvent.click(screen.getByRole("button", { name: "Choose another shell" }));
    expect(analytics).toHaveBeenCalledTimes(3);
    await userEvent.click(screen.getByRole("menuitem", { name: "bash" }));
    expect(onRunCommand).toHaveBeenCalledTimes(1);
    await userEvent.type(appList()!, "bash");
    await userEvent.keyboard("{Enter}");
    expect(onRunCommand).toHaveBeenCalledTimes(2);
    expect(analytics.mock.calls).toEqual(
      ["files", "space_existing", "recent", "shell", "shell"].map((category) => [
        {
          type: "click",
          componentId: `workspace.new_tab.${category}`,
          componentKind: undefined,
        },
      ]),
    );
  });

  it("records keyboard and menu default terminal picks once each", async () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    renderPage();
    await userEvent.keyboard("{Enter}");
    await userEvent.keyboard("{ArrowRight}");
    await userEvent.click(screen.getByRole("menuitem", { name: "zsh (default)" }));
    expect(analytics.mock.calls).toEqual([
      [{ type: "click", componentId: "workspace.new_tab.terminal", componentKind: undefined }],
      [{ type: "click", componentId: "workspace.new_tab.terminal", componentKind: undefined }],
    ]);
  });
});
