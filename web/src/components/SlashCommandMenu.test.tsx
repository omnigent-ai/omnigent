import {
  act,
  cleanup,
  createEvent,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type McpServerRow,
  matchSlashCommandInvocation,
  BUILTIN_SLASH_COMMANDS,
  rankedSlashCommandNames,
  skillDisplayNames,
  skillMenuDescription,
  SlashCommandMenu,
  slashCommandStaysInBrowser,
  splitHarnessCommands,
} from "./SlashCommandMenu";

afterEach(cleanup);

describe("splitHarnessCommands", () => {
  it("separates the harness CLI's commands from skills, keeping order", () => {
    const review = { name: "review", description: "Review" };
    const deploy = { name: "deploy", description: "Deploy", kind: "command" as const };
    const lint = { name: "lint", description: "Lint", kind: "skill" as const };
    expect(splitHarnessCommands([review, deploy, lint])).toEqual({
      skills: [review, lint],
      commands: [deploy],
    });
  });
});

describe("exact command match ranking", () => {
  const skills = { "/team-1on1s": "Plan 1:1s", "/team": "Orchestrate a team" };

  it("puts an exact name ahead of longer names that start with it", () => {
    expect(rankedSlashCommandNames(skills, "team", new Set())).toEqual(["/team", "/team-1on1s"]);
    expect(rankedSlashCommandNames(skills, "TEAM", new Set())).toEqual(["/team", "/team-1on1s"]);
  });

  it("keeps the exact name first within its group, and built-ins above skills", () => {
    const commands = { "/teams-sync": "", "/team-1on1s": "", "/team": "", "/teammate": "" };
    expect(rankedSlashCommandNames(commands, "team", new Set(["/teammate"]))).toEqual([
      "/teammate",
      "/team",
      "/teams-sync",
      "/team-1on1s",
    ]);
  });
});

describe("builtin command matching", () => {
  it("matches /new by its command name rather than a display alias", () => {
    expect(rankedSlashCommandNames(BUILTIN_SLASH_COMMANDS, "n")).toContain("/new");
    expect(rankedSlashCommandNames(BUILTIN_SLASH_COMMANDS, "sess")).not.toContain("/new");
  });
});

describe("matchSlashCommandInvocation", () => {
  const commands = [
    "/review",
    "/review-pr",
    "/Simplified Technical English",
    "/Simplified Technical English (ASD-STE100)",
  ];

  it("prefers the longest known name that ends at a word boundary", () => {
    expect(matchSlashCommandInvocation("/review-pr 123", commands)).toEqual({
      command: "/review-pr",
      args: "123",
    });
    expect(
      matchSlashCommandInvocation("/Simplified Technical English (ASD-STE100) now", commands),
    ).toEqual({ command: "/Simplified Technical English (ASD-STE100)", args: "now" });
    expect(matchSlashCommandInvocation("  /Simplified Technical English  ", commands)).toEqual({
      command: "/Simplified Technical English",
      args: "",
    });
  });

  it("rejects text that only shares a prefix with a known name", () => {
    expect(matchSlashCommandInvocation("/reviewer 123", commands)).toBeNull();
    expect(matchSlashCommandInvocation("/Simplified Technical", commands)).toBeNull();
    expect(matchSlashCommandInvocation("/Review-pr 123", commands)).toBeNull();
  });
});

describe("slashCommandStaysInBrowser", () => {
  const builtins = { "/context": "", "/model": "", "/compact": "", "/help": "" };
  const commands = [...Object.keys(builtins), "/help desk", "/rewind"];
  const staysInBrowser = (text: string) => slashCommandStaysInBrowser(text, commands, builtins);

  it("keeps a browser-only built-in, or its partly typed name, in the browser", () => {
    for (const text of ["/conte", "/context", "/Context", "/HELP", "/model", "/model "]) {
      expect(staysInBrowser(text)).toBe(true);
    }
  });

  it("sends a model switch, harness command, skill, or unknown command to the runner", () => {
    for (const text of ["/model gpt-5", "/compact", "/help desk tickets", "/rewind", "/foo"]) {
      expect(staysInBrowser(text)).toBe(false);
    }
  });
});

const props = {
  query: "",
  activeIndex: -1,
  onSelect: vi.fn(),
  commands: { "/help": "Show help" },
};

describe("skill discovery state", () => {
  it("keeps Commands usable while the Skills section loads", () => {
    const onSelect = vi.fn();
    render(<SlashCommandMenu {...props} skillsStatus="loading" onSelect={onSelect} />);
    expect(screen.getByTestId("slash-command-menu")).toHaveClass("menu-surface", "w-full");
    expect(screen.getByTestId("slash-command-menu")).not.toHaveClass("w-[28rem]");
    expect(screen.getByText("Commands")).toBeVisible();
    expect(screen.getByText("Skills")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Loading skills…");
    fireEvent.click(screen.getByTestId("slash-menu-item-help"));
    expect(onSelect).toHaveBeenCalledWith("/help");
  });

  it("shows loading with no matches and fills the open menu when skills arrive", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} query="review" skillsStatus="loading" />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Loading skills…");
    rerender(
      <SlashCommandMenu
        {...props}
        query="review"
        skillsStatus="ready"
        commands={{ ...props.commands, "/code-review": "Review code" }}
      />,
    );
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("slash-menu-item-code-review")).toBeVisible();
  });

  it("stops loading when discovery successfully finds no skills", () => {
    const { rerender } = render(<SlashCommandMenu {...props} skillsStatus="loading" />);
    rerender(<SlashCommandMenu {...props} skillsStatus="ready" />);
    expect(screen.getByRole("status")).toHaveTextContent("No skills available");
    expect(screen.queryByText("Loading skills…")).toBeNull();
  });

  it("keeps cached skills visible during a refresh or failure and offers retry", () => {
    const onRetrySkills = vi.fn();
    const commands = { "/review": "Review code" };
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} skillsStatus="loading" />,
    );
    expect(screen.getByTestId("slash-menu-item-review")).toBeVisible();
    rerender(
      <SlashCommandMenu
        {...props}
        commands={commands}
        skillsStatus="error"
        onRetrySkills={onRetrySkills}
      />,
    );
    expect(screen.getByTestId("slash-menu-item-review")).toBeVisible();
    expect(screen.queryByText("Loading skills…")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetrySkills).toHaveBeenCalledOnce();
  });

  it("shows disconnected state without a spinner", () => {
    render(<SlashCommandMenu {...props} skillsStatus="unavailable" />);
    expect(screen.getByRole("status")).toHaveTextContent("Skills unavailable while disconnected.");
  });

  it("explains an incomplete catalog instead of calling it empty and offers retry", () => {
    const onRetrySkills = vi.fn();
    const warning = "Codex plugin skills unavailable: `codex plugin list` exited 1: Error: broken";
    const { rerender } = render(
      <SlashCommandMenu
        {...props}
        skillsStatus="ready"
        skillsWarnings={[warning]}
        onRetrySkills={onRetrySkills}
      />,
    );
    expect(screen.getByText("Skills")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(warning);
    expect(screen.queryByText("No skills available")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetrySkills).toHaveBeenCalledOnce();

    // Skills that were read still list alongside the explanation and its Retry.
    rerender(
      <SlashCommandMenu
        {...props}
        commands={{ ...props.commands, "/review": "Review code" }}
        skillsStatus="ready"
        skillsWarnings={[warning]}
        onRetrySkills={onRetrySkills}
      />,
    );
    expect(screen.getByTestId("slash-menu-item-review")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(warning);
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();

    // A filter that matches nothing still says so, next to the explanation.
    rerender(
      <SlashCommandMenu
        {...props}
        query="zzz"
        commands={{ ...props.commands, "/review": "Review code" }}
        skillsStatus="ready"
        skillsWarnings={[warning]}
        onRetrySkills={onRetrySkills}
      />,
    );
    const rows = screen.getAllByRole("status").map((row) => row.textContent ?? "");
    expect(rows.some((text) => text.includes(warning))).toBe(true);
    expect(rows.some((text) => text.includes("No matching skills"))).toBe(true);
  });

  it("preserves the existing empty-menu behavior when discovery state is absent", () => {
    const { container } = render(<SlashCommandMenu {...props} commands={{}} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("full skill descriptions", () => {
  const triage =
    "Given the current conversation's context (a bug, error, crash, regression, test failure, " +
    "or feature-compatibility issue), file a ticket with reproduction steps and the owning team.";
  const commands = { "/help": "Show help", "/triage": triage, "/review": "Review code" };
  const description = (name: string) => screen.getByTestId(`slash-menu-description-${name}`);

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  function advanceTimers(milliseconds: number) {
    act(() => {
      vi.advanceTimersByTime(milliseconds);
    });
  }

  /** Make a row's one-line description report overflow, as layout would when it is cut off. */
  function overflowDescription(name: string, scrollWidth: number) {
    const element = description(name);
    Object.defineProperty(element, "clientWidth", { configurable: true, value: 200 });
    Object.defineProperty(element, "scrollWidth", { configurable: true, value: scrollWidth });
  }

  it("shows a cut-off description in full in a hover tooltip after a short delay", () => {
    render(<SlashCommandMenu {...props} commands={commands} activeIndex={0} />);
    overflowDescription("triage", 900);
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-triage"));
    // A pointer passing over rows shouldn't flash tooltips; the menu waits 400 ms.
    advanceTimers(399);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
    advanceTimers(1);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toHaveTextContent(triage);
  });

  it("keeps the full hover delay on a cut-off row after resting on a row that fits", () => {
    render(<SlashCommandMenu {...props} commands={commands} activeIndex={0} />);
    overflowDescription("review", 200);
    overflowDescription("triage", 900);
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-review"));
    advanceTimers(500);
    fireEvent.pointerLeave(screen.getByTestId("slash-menu-item-review"));
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-triage"));
    advanceTimers(399);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
    advanceTimers(1);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toHaveTextContent(triage);
  });

  it("shows a cut-off description once the keyboard highlight rests on its row", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} activeIndex={0} />,
    );
    overflowDescription("triage", 900);
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={1} />);
    advanceTimers(399);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
    advanceTimers(1);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toHaveTextContent(triage);
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={2} />);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
  });

  it("rechecks the highlighted row when its description changes", () => {
    const fitting = { ...commands, "/triage": "File a ticket" };
    const { rerender } = render(<SlashCommandMenu {...props} commands={fitting} activeIndex={1} />);
    overflowDescription("triage", 200);
    advanceTimers(400);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
    overflowDescription("triage", 900);
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={1} />);
    advanceTimers(400);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toHaveTextContent(triage);
    overflowDescription("triage", 200);
    rerender(<SlashCommandMenu {...props} commands={fitting} activeIndex={1} />);
    advanceTimers(400);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
  });

  it("drops a pending tooltip when the highlight moves on before the delay ends", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} activeIndex={1} />,
    );
    overflowDescription("triage", 900);
    advanceTimers(200);
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={2} />);
    advanceTimers(500);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
  });

  it("drops a pending hover when the highlight moves and keeps one tooltip open", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} activeIndex={0} />,
    );
    overflowDescription("triage", 900);
    overflowDescription("review", 900);
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-triage"));
    advanceTimers(200);
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={2} />);
    advanceTimers(300);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
    advanceTimers(100);
    expect(screen.getByTestId("slash-menu-tooltip-review")).toBeInTheDocument();
    // A new hover replaces the highlighted row's tooltip instead of opening beside it.
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-triage"));
    advanceTimers(400);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toBeInTheDocument();
    expect(screen.queryByTestId("slash-menu-tooltip-review")).toBeNull();
  });

  it("pages an overflowing tooltip with plain PageUp and PageDown only", () => {
    render(<SlashCommandMenu {...props} commands={commands} activeIndex={1} />);
    overflowDescription("triage", 900);
    advanceTimers(400);
    const tooltip = screen.getByTestId("slash-menu-tooltip-triage");
    const scrollBy = vi.fn();
    Object.assign(tooltip, { scrollBy });
    tooltip.style.lineHeight = "16px";
    Object.defineProperty(tooltip, "clientHeight", { configurable: true, value: 254 });
    Object.defineProperty(tooltip, "scrollHeight", { configurable: true, value: 900 });
    // fireEvent returns false when a listener prevented the key's default action.
    expect(fireEvent.keyDown(document.body, { key: "PageDown" })).toBe(false);
    expect(fireEvent.keyDown(document.body, { key: "PageUp" })).toBe(false);
    expect(fireEvent.keyDown(document.body, { key: "PageDown", shiftKey: true })).toBe(true);
    const consumed = createEvent.keyDown(document.body, { key: "PageDown" });
    consumed.preventDefault();
    fireEvent(document.body, consumed);
    Object.defineProperty(tooltip, "scrollHeight", { configurable: true, value: 254 });
    expect(fireEvent.keyDown(document.body, { key: "PageDown" })).toBe(true);
    expect(scrollBy.mock.calls).toEqual([[{ top: 222 }], [{ top: -222 }]]);
  });

  it("closes a hover tooltip when the highlight moves between other rows", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} activeIndex={0} />,
    );
    overflowDescription("triage", 900);
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-triage"));
    advanceTimers(400);
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toBeInTheDocument();
    // The pointer stays on the row, so only the highlight change can close it.
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={2} />);
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).toBeNull();
  });

  it("shows no tooltip for a description that already fits", () => {
    const { rerender } = render(
      <SlashCommandMenu {...props} commands={commands} activeIndex={0} />,
    );
    overflowDescription("review", 200);
    fireEvent.pointerMove(screen.getByTestId("slash-menu-item-review"));
    advanceTimers(500);
    expect(screen.queryByTestId("slash-menu-tooltip-review")).toBeNull();
    rerender(<SlashCommandMenu {...props} commands={commands} activeIndex={2} />);
    advanceTimers(500);
    expect(screen.queryByTestId("slash-menu-tooltip-review")).toBeNull();
  });
});

describe("skill display names", () => {
  it("types the directory name and labels the row with the frontmatter name", () => {
    const skill = {
      name: "asd-ste100",
      description: "Write in Simplified Technical English",
      display_name: "Simplified Technical English (ASD-STE100)",
    };
    const onSelect = vi.fn();
    render(
      <SlashCommandMenu
        {...props}
        query="asd"
        onSelect={onSelect}
        commands={{ "/asd-ste100": skillMenuDescription(skill) }}
      />,
    );
    const row = screen.getByTestId("slash-menu-item-asd-ste100");
    expect(row).toHaveTextContent(
      "/asd-ste100Simplified Technical English (ASD-STE100) — Write in Simplified Technical English",
    );
    fireEvent.click(row);
    expect(onSelect).toHaveBeenCalledWith("/asd-ste100");
  });

  it("omits a display name that adds nothing beyond the command", () => {
    expect(skillMenuDescription({ name: "review", description: "Review code" })).toBe(
      "Review code",
    );
    expect(
      skillMenuDescription({ name: "review", description: "Review code", display_name: "review" }),
    ).toBe("Review code");
    expect(skillMenuDescription({ name: "ste", description: "", display_name: "STE" })).toBe("STE");
  });
});

describe("skill display name matching", () => {
  const skills = [
    {
      name: "asd-ste100",
      description: "STE",
      display_name: "Simplified Technical English (ASD-STE100)",
    },
    { name: "english-tutor", description: "Tutor", display_name: null },
  ];
  const commands = Object.fromEntries(skills.map((s) => [`/${s.name}`, s.description]));
  const labels = skillDisplayNames(skills, "/");

  it("finds a skill by its display name and selects the command", () => {
    expect(labels).toEqual({ "/asd-ste100": "Simplified Technical English (ASD-STE100)" });
    const onSelect = vi.fn();
    render(
      <SlashCommandMenu
        {...props}
        query="simplified"
        onSelect={onSelect}
        commands={commands}
        labels={labels}
      />,
    );
    fireEvent.click(screen.getByTestId("slash-menu-item-asd-ste100"));
    expect(onSelect).toHaveBeenCalledWith("/asd-ste100");
  });

  it("ranks command-name matches ahead of display-name-only matches", () => {
    expect(rankedSlashCommandNames(commands, "english", new Set(), labels)).toEqual([
      "/english-tutor",
      "/asd-ste100",
    ]);
    // Without labels, the display name is not searchable.
    expect(rankedSlashCommandNames(commands, "simplified", new Set())).toEqual([]);
  });
});

describe("/mcp panel connection state", () => {
  const menuProps = { query: "", activeIndex: -1, onSelect: vi.fn(), commands: {} };

  function renderPanel(overrides: Partial<Parameters<typeof SlashCommandMenu>[0]>) {
    return render(
      <MemoryRouter>
        <SlashCommandMenu {...menuProps} showMcpServers {...overrides} />
      </MemoryRouter>,
    );
  }

  it("labels connected and sign-in-required rows and leaves stateless rows unlabeled", () => {
    renderPanel({
      mcpServers: [
        { name: "github", description: "GitHub tools", connection: "connected" },
        { name: "tracker", connection: "sign-in-required", signIn: { kind: "inline" } },
        { name: "gone", connection: "unavailable" },
        { name: "local-files" },
      ],
      onMcpSignIn: vi.fn(),
    });
    expect(screen.getByTestId("mcp-server-row-github")).toHaveTextContent("Connected");
    expect(screen.getByTestId("mcp-server-row-tracker")).toHaveTextContent("Sign-in required");
    expect(screen.getByTestId("mcp-server-row-gone")).toHaveTextContent(
      "Not available to your account",
    );
    expect(screen.getByTestId("mcp-server-row-local-files")).toHaveTextContent(/^local-files$/);
    // Only the row that needs it offers the action.
    expect(screen.getAllByRole("button", { name: "Sign in" })).toHaveLength(1);
  });

  it("runs the inline sign-in for the row and shows its progress and failure", () => {
    const onMcpSignIn = vi.fn();
    const row: McpServerRow = {
      name: "tracker",
      connection: "sign-in-required",
      signIn: { kind: "inline" },
    };
    const panel = (extra: Partial<Parameters<typeof SlashCommandMenu>[0]> = {}) => (
      <MemoryRouter>
        <SlashCommandMenu
          {...menuProps}
          showMcpServers
          mcpServers={[row]}
          onMcpSignIn={onMcpSignIn}
          {...extra}
        />
      </MemoryRouter>
    );
    const { rerender } = render(panel());
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(onMcpSignIn).toHaveBeenCalledWith("tracker");

    rerender(panel({ mcpAuthorizingName: "tracker" }));
    expect(screen.getByRole("button", { name: "Signing in…" })).toBeDisabled();

    rerender(
      panel({
        mcpSignInError: { name: "tracker", message: "Sign-in cancelled. Try again when ready." },
      }),
    );
    expect(
      within(screen.getByTestId("mcp-server-row-tracker")).getByRole("alert"),
    ).toHaveTextContent("Sign-in cancelled");
    expect(screen.getByRole("button", { name: "Sign in" })).not.toBeDisabled();
  });

  it("opens a host-managed sign-in page in a new tab", () => {
    renderPanel({
      mcpServers: [
        {
          name: "linear",
          connection: "sign-in-required",
          signIn: { kind: "url", url: "https://auth.example.com/start" },
        },
      ],
      onMcpSignIn: vi.fn(),
    });
    const link = screen.getByRole("link", { name: "Sign in" });
    expect(link).toHaveAttribute("href", "https://auth.example.com/start");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
  });

  it("disables every Sign in while one is running, labelling only the active row", () => {
    renderPanel({
      mcpServers: [
        { name: "tracker", connection: "sign-in-required", signIn: { kind: "inline" } },
        { name: "wiki", connection: "sign-in-required", signIn: { kind: "inline" } },
      ],
      onMcpSignIn: vi.fn(),
      mcpAuthorizingName: "tracker",
    });
    // A second popup would silently abort the first, so no row invites one.
    expect(screen.getByRole("button", { name: "Signing in…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Sign in" })).toBeDisabled();
  });

  it("offers nothing to click when a row needs sign-in but names no way to do it", () => {
    // A host server whose manager reported no usable URL: the state is still worth
    // showing, but the panel has no sign-in to run for it.
    renderPanel({
      mcpServers: [{ name: "linear", connection: "sign-in-required" }],
      onMcpSignIn: vi.fn(),
    });
    expect(screen.getByTestId("mcp-server-row-linear")).toHaveTextContent("Sign-in required");
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(screen.queryByRole("link", { name: /Sign in/ })).toBeNull();
  });

  it("sends a token- or workspace-based service to Settings instead of a popup", () => {
    renderPanel({
      mcpServers: [
        {
          name: "wiki",
          connection: "sign-in-required",
          signIn: { kind: "settings", href: "/settings/mcp" },
        },
      ],
      onMcpSignIn: vi.fn(),
    });
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(screen.getByRole("link", { name: "Sign in from Settings" })).toHaveAttribute(
      "href",
      "/settings/mcp",
    );
  });

  it("shows what the session's harness holds and reconnects only troubled rows", () => {
    const onMcpReconnect = vi.fn();
    const rows: McpServerRow[] = [
      { name: "docs", live: { status: "connected" }, liveName: "docs" },
      {
        name: "search",
        connection: "connected",
        live: { status: "failed", error: "token expired" },
        liveName: "plugin:tools:search",
      },
      { name: "wiki", live: { status: "needs-auth" }, liveName: "wiki" },
      { name: "calendar", live: { status: "pending" }, liveName: "calendar" },
      { name: "local-files" },
      { name: "mail", connection: "connected", live: { status: "not-loaded" } },
      {
        name: "notes",
        connection: "sign-in-required",
        signIn: { kind: "url", url: "https://example.com/sign-in" },
        live: { status: "needs-auth" },
        liveName: "notes",
      },
    ];
    const panel = (extra: Partial<Parameters<typeof SlashCommandMenu>[0]> = {}) => (
      <MemoryRouter>
        <SlashCommandMenu
          {...menuProps}
          showMcpServers
          mcpServers={rows}
          onMcpReconnect={onMcpReconnect}
          {...extra}
        />
      </MemoryRouter>
    );
    const { rerender } = render(panel());
    expect(screen.getByTestId("mcp-live-status-docs")).toHaveTextContent(
      "In this session: Connected",
    );
    expect(screen.getByTestId("mcp-live-status-search")).toHaveTextContent(
      "In this session: Failed: token expired",
    );
    // A registry account state and the harness's own state are told apart.
    expect(screen.getByTestId("mcp-server-row-search")).toHaveTextContent("Account: Connected");
    expect(screen.getByTestId("mcp-live-status-wiki")).toHaveTextContent("Needs sign-in");
    expect(screen.getByTestId("mcp-live-status-calendar")).toHaveTextContent("Connecting…");
    expect(screen.queryByTestId("mcp-live-status-local-files")).toBeNull();
    // A signed-in account the session never loaded is not shown as simply connected.
    expect(screen.getByTestId("mcp-server-row-mail")).toHaveTextContent("Account: Connected");
    expect(screen.getByTestId("mcp-live-status-mail")).toHaveTextContent(
      "In this session: Not loaded",
    );
    // A row that still needs its account signed in offers that, not a Reconnect too.
    expect(
      within(screen.getByTestId("mcp-server-row-notes")).getByRole("link", { name: /Sign in/ }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Reconnect" }).map((b) => b.dataset.testid),
    ).toEqual(["mcp-reconnect-search", "mcp-reconnect-wiki"]);

    fireEvent.click(screen.getByTestId("mcp-reconnect-search"));
    expect(onMcpReconnect).toHaveBeenCalledWith("plugin:tools:search");

    rerender(panel({ mcpReconnectingName: "plugin:tools:search" }));
    expect(screen.getByRole("button", { name: "Reconnecting…" })).toBeDisabled();
    // The harness takes one control request at a time.
    expect(screen.getByTestId("mcp-reconnect-wiki")).toBeDisabled();

    rerender(
      panel({ mcpReconnectError: { name: "plugin:tools:search", message: "token expired" } }),
    );
    expect(
      within(screen.getByTestId("mcp-server-row-search")).getByRole("alert"),
    ).toHaveTextContent("Reconnect failed: token expired");
    expect(within(screen.getByTestId("mcp-server-row-wiki")).queryByRole("alert")).toBeNull();

    // Once the row recovers, the old failure is no longer shown.
    const recovered = rows.map((row) =>
      row.liveName === "plugin:tools:search" ? { ...row, live: { status: "connected" } } : row,
    );
    rerender(
      panel({
        mcpServers: recovered,
        mcpReconnectError: { name: "plugin:tools:search", message: "token expired" },
      }),
    );
    expect(within(screen.getByTestId("mcp-server-row-search")).queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("mcp-reconnect-error")).toBeNull();

    // With live status unavailable no row carries the name, so the panel shows the refusal.
    rerender(
      panel({
        mcpServers: rows.map((row) => ({ ...row, live: undefined, liveName: undefined })),
        mcpReconnectError: { name: "plugin:tools:search", message: "token expired" },
      }),
    );
    expect(screen.getByTestId("mcp-reconnect-error")).toHaveTextContent(
      "Reconnecting plugin:tools:search failed: token expired",
    );
  });

  it("enables and disables servers the harness can switch, and reconnects enabled ones", () => {
    const onMcpSetEnabled = vi.fn();
    const onMcpReconnect = vi.fn();
    const rows: McpServerRow[] = [
      { name: "docs", live: { status: "enabled" }, liveName: "docs" },
      { name: "search", live: { status: "disabled" }, liveName: "plugin:tools:search" },
      // Turned off in Omnigent's Settings, so the session never loaded it.
      { name: "mail", live: { status: "not-loaded" } },
    ];
    const panel = (extra: Partial<Parameters<typeof SlashCommandMenu>[0]> = {}) => (
      <MemoryRouter>
        <SlashCommandMenu
          {...menuProps}
          showMcpServers
          mcpServers={rows}
          onMcpReconnect={onMcpReconnect}
          onMcpSetEnabled={onMcpSetEnabled}
          {...extra}
        />
      </MemoryRouter>
    );
    const { rerender } = render(panel());
    expect(screen.getByTestId("mcp-live-status-docs")).toHaveTextContent(
      "In this session: Enabled",
    );
    expect(screen.getByTestId("mcp-live-status-search")).toHaveTextContent(
      "In this session: Disabled",
    );
    expect(screen.getByTestId("mcp-toggle-docs")).toHaveTextContent("Disable");
    expect(screen.getByTestId("mcp-toggle-search")).toHaveTextContent("Enable");
    expect(screen.queryByTestId("mcp-toggle-mail")).toBeNull();
    // A disabled server has nothing to reconnect.
    expect(
      screen.getAllByRole("button", { name: "Reconnect" }).map((b) => b.dataset.testid),
    ).toEqual(["mcp-reconnect-docs"]);

    fireEvent.click(screen.getByTestId("mcp-toggle-docs"));
    expect(onMcpSetEnabled).toHaveBeenCalledWith("docs", false);
    fireEvent.click(screen.getByTestId("mcp-toggle-search"));
    expect(onMcpSetEnabled).toHaveBeenCalledWith("plugin:tools:search", true);

    rerender(panel({ mcpToggling: { name: "docs", enabled: false } }));
    expect(screen.getByRole("button", { name: "Disabling…" })).toBeDisabled();
    expect(screen.getByTestId("mcp-toggle-search")).toBeDisabled();
    expect(screen.getByTestId("mcp-reconnect-docs")).toBeDisabled();

    rerender(
      panel({
        mcpToggleError: {
          name: "plugin:tools:search",
          enabled: true,
          message: "Wait until it is idle.",
        },
      }),
    );
    expect(
      within(screen.getByTestId("mcp-server-row-search")).getByRole("alert"),
    ).toHaveTextContent("Enable failed: Wait until it is idle.");
    expect(within(screen.getByTestId("mcp-server-row-docs")).queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("mcp-toggle-error")).toBeNull();

    // An enable that failed but applied late leaves no stale error on the enabled row.
    rerender(panel({ mcpToggleError: { name: "docs", enabled: true, message: "Timed out." } }));
    expect(within(screen.getByTestId("mcp-server-row-docs")).queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("mcp-toggle-error")).toBeNull();

    // A refusal that leaves the session without live rows still shows for the panel.
    rerender(
      panel({
        mcpServers: [],
        mcpToggleError: { name: "docs", enabled: false, message: "The agent is not running." },
      }),
    );
    expect(screen.getByTestId("mcp-toggle-error")).toHaveTextContent(
      "Disabling docs failed: The agent is not running.",
    );
    expect(screen.queryByText("No MCP servers enabled for this session.")).toBeNull();
  });

  it("offers no Reconnect or Disable to a read-only viewer", () => {
    renderPanel({
      mcpServers: [
        { name: "wiki", live: { status: "failed" }, liveName: "wiki" },
        { name: "docs", live: { status: "enabled" }, liveName: "docs" },
      ],
    });
    expect(screen.getByTestId("mcp-live-status-wiki")).toHaveTextContent("Failed");
    expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Disable" })).toBeNull();
  });
});

describe("placement", () => {
  it("opens above the prompt by default and below its first line when placed below", () => {
    const { rerender } = render(<SlashCommandMenu {...props} />);
    expect(screen.getByTestId("slash-command-menu").className).toContain("bottom-full");

    rerender(<SlashCommandMenu {...props} placement="below" />);
    const menu = screen.getByTestId("slash-command-menu");
    expect(menu.className).toContain("top-11");
    expect(menu.className).not.toContain("bottom-full");
    // Capped to the window, it clips rather than scrolls, leaving its list the only scroller.
    expect(menu.className).toContain("overflow-hidden");
    expect(menu.className).not.toContain("overflow-y-auto");
  });
});
