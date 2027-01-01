// The page an empty workspace tab shows: the workspace's apps as cards over a
// filterable, keyboard-driven list. Picking one turns the tab into that app; the tab store
// decides how (show a place, or run a command such as starting a shell).

import {
  BotIcon,
  ChevronDownIcon,
  FolderTreeIcon,
  GitCompareIcon,
  GitPullRequestIcon,
  ListChecksIcon,
  GlobeIcon,
  MonitorPlayIcon,
  PanelsTopLeftIcon,
  MessageSquarePlusIcon,
  SquareTerminalIcon,
  TextSearchIcon,
  type LucideIcon,
} from "lucide-react";
import { type ReactNode, useMemo, useRef, useState } from "react";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useOmnigentAnalytics } from "@/lib/analytics";
import type { QuickPickItem } from "@/components/ui/quick-pick/model";
import { QuickPick } from "@/components/ui/quick-pick/QuickPick";
import type { SandboxResumeStatus } from "@/lib/sandboxResume";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import type { WorkspaceCommand } from "@/shell/workspaceCommands/model";

import {
  newTabEntries,
  shellChoiceEntries,
  type NewTabAction,
  type NewTabEntry,
  type NewTabSpace,
} from "./newTabEntries";
import type { WorkspacePlace } from "./workspacePlace";

const ICONS: Record<string, LucideIcon> = {
  terminal: SquareTerminalIcon,
  files: FolderTreeIcon,
  changes: GitCompareIcon,
  pulls: GitPullRequestIcon,
  agents: BotIcon,
  tasks: ListChecksIcon,
  "side-chat": MessageSquarePlusIcon,
  browser: GlobeIcon,
  "chrome-browser": MonitorPlayIcon,
  search: TextSearchIcon,
  space: PanelsTopLeftIcon,
};

/** A place to go back to, as the page lists it under Recent. */
export interface NewTabRecent {
  /** The place's identity; the row's ID is `recent:<identity>`. */
  identity: string;
  label: string;
  /** Quiet text after the label, such as a file's folder. */
  description?: string;
  /** Kept at the trailing edge when the row is tight, such as a pull request's number. */
  detail?: string;
  /** Hidden terms that also match, such as a pull request's author. */
  keywords?: readonly string[];
  icon: ReactNode;
}

/** The apps always shown as cards; Browser, or Agents without one, joins them. The rest are rows. */
const CARD_APPS: readonly string[] = ["terminal", "side-chat", "changes", "files", "pulls"];

/** The terminal's hint names its shell and says when it waits on the sandbox. */
function appHint(entry: NewTabEntry, sandbox: SandboxResumeStatus): string | undefined {
  switch (entry.id) {
    case "terminal": {
      const shell = entry.description ?? "a shell";
      if (sandbox === "resuming") return `Opens ${shell} once the sandbox resumes`;
      if (sandbox === "asleep" || sandbox === "failed") {
        return `Resumes the sandbox, then opens ${shell}`;
      }
      return entry.description ? `Run commands in ${entry.description}` : "Run commands";
    }
    case "side-chat":
      return "Ask a quick question on the side";
    case "changes":
      return "Review local changes before pushing";
    case "files":
      return "Browse and open the workspace's files";
    case "pulls":
      return "Review the pull requests for this workspace";
    case "agents":
      return "See agents working on this session";
    case "tasks":
      return "Follow this session's tasks";
    case "browser":
      return "Open a web page";
    case "chrome-browser":
      return "Use Chrome from this session's host";
    case "space":
      return "Build a small app beside the chat";
    case "search":
      return "Find text in the workspace's files";
    default:
      return entry.description;
  }
}

type PageAction = NewTabAction | { kind: "recent"; identity: string };

const RECENT_PREFIX = "recent:";

export interface NewTabPageProps {
  /** The workspace's open commands, as the "+" menu and ⌘K list them. */
  commands: readonly WorkspaceCommand[];
  /** Whether "Search text" can open the workspace text search on this session. */
  textSearch: boolean;
  /** New space and the spaces the session can show, where the server has spaces. */
  spaces?: readonly NewTabSpace[];
  /** Open the workspace text search; this tab stays as it is. */
  onTextSearch: () => void;
  /** Show `place` in this tab, such as the Files tree or a blank browser page. */
  onOpenPlace: (place: WorkspacePlace) => void;
  /** Run an app's command in this tab's place, such as starting a shell. */
  onRunCommand: (command: WorkspaceCommand) => void;
  /** Places to go back to, newest first; the Recent section hides when there are none. */
  recents?: readonly NewTabRecent[];
  /** Go to a recent place; this tab gives way to it. */
  onOpenRecent?: (identity: string) => void;
  /** Escape on the app list, such as closing the empty tab. */
  onDismiss?: () => void;
  /** The session's sandbox, when it's stopped: Terminal says it waits on it. */
  sandbox?: SandboxResumeStatus;
  /** Shown above the apps, such as the sandbox's Resume notice. */
  notice?: ReactNode;
  autoFocus?: boolean;
}

interface PageState {
  query: string;
  activeId: string | null;
}

const FRESH_PAGE: PageState = { query: "", activeId: null };

function iconIdOf(id: string): string {
  if (id.startsWith("shell:")) return "terminal";
  if (id.startsWith("space:")) return "space";
  return id;
}

/** An item's analytics name: an app's ID, or a bounded stand-in for shell, space and place names. */
function pickCategory(id: string): string {
  if (id.startsWith("shell:")) return "shell";
  if (id.startsWith("space:")) return "space_existing";
  if (id.startsWith(RECENT_PREFIX)) return "recent";
  return id;
}

function toItem(
  entry: NewTabEntry,
  card: boolean,
  sandbox: SandboxResumeStatus,
): QuickPickItem<PageAction> {
  const Icon = ICONS[iconIdOf(entry.id)] ?? SquareTerminalIcon;
  const shortcut = entry.shortcut ? shortcutKeys(entry.shortcut) : undefined;
  return {
    id: entry.id,
    label: entry.label,
    description: appHint(entry, sandbox),
    keywords: entry.keywords,
    icon: <Icon aria-hidden className="size-4 text-muted-foreground" />,
    iconTile: true,
    ...(shortcut ? { shortcut } : {}),
    ...(entry.disabledReason ? { disabledReason: entry.disabledReason } : {}),
    ...(card ? { group: "Apps", layout: "card" as const } : { group: "More" }),
    rememberInHistory: false,
    value: entry.action,
  };
}

function recentItem(recent: NewTabRecent): QuickPickItem<PageAction> {
  return {
    id: `${RECENT_PREFIX}${recent.identity}`,
    label: recent.label,
    ...(recent.description ? { description: recent.description } : {}),
    ...(recent.detail
      ? { accessory: <span className="text-sm text-muted-foreground">{recent.detail}</span> }
      : {}),
    ...(recent.keywords ? { keywords: recent.keywords } : {}),
    icon: recent.icon,
    iconTile: true,
    group: "Recent",
    value: { kind: "recent", identity: recent.identity },
  };
}

export function NewTabPage({
  commands,
  textSearch,
  spaces,
  onTextSearch,
  onOpenPlace,
  onRunCommand,
  recents,
  onOpenRecent,
  onDismiss,
  sandbox = "none",
  notice,
  autoFocus = true,
}: NewTabPageProps) {
  const [page, setPage] = useState<PageState>(FRESH_PAGE);
  const [shellMenuOpen, setShellMenuOpen] = useState(false);
  const queryFieldRef = useRef<HTMLInputElement | null>(null);
  const { trackClick } = useOmnigentAnalytics();
  const rootEntries = useMemo(
    () => newTabEntries({ commands, textSearch, spaces }),
    [commands, textSearch, spaces],
  );
  const shellChoices = useMemo(() => shellChoiceEntries(commands), [commands]);
  const canChooseShell =
    shellChoices.length > 1 &&
    rootEntries.some((entry) => entry.id === "terminal" && !entry.disabledReason);
  // A menu that closed because Terminal went away stays closed when it comes back.
  if (shellMenuOpen && !canChooseShell) setShellMenuOpen(false);

  const trackPick = (id: string) => trackClick(`workspace.new_tab.${pickCategory(id)}`);

  const appItems = useMemo(() => {
    // Only the desktop app lists its own browser.
    const lastCard = rootEntries.some((entry) => entry.id === "browser") ? "browser" : "agents";
    return rootEntries.map((entry) =>
      toItem(entry, entry.id === lastCard || CARD_APPS.includes(entry.id), sandbox),
    );
  }, [rootEntries, sandbox]);
  const recentItems = useMemo(() => (recents ?? []).map(recentItem), [recents]);
  // Without a query, other shells wait in Terminal's menu; a search lists them as rows.
  const visibleApps = appItems
    .filter((item) => page.query.trim() !== "" || !item.id.startsWith("shell:"))
    .map((item) => {
      if (item.id !== "terminal" || !canChooseShell || page.query.trim() !== "") return item;
      return {
        ...item,
        cardTrailing: (
          <DropdownMenu open={shellMenuOpen} onOpenChange={setShellMenuOpen}>
            <Tooltip>
              <TooltipTrigger asChild>
                <DropdownMenuTrigger asChild>
                  <button
                    type="button"
                    aria-label="Choose another shell"
                    className="flex shrink-0 items-center rounded-r-lg border-l border-border px-2 text-muted-foreground hover:bg-muted hover:text-foreground"
                  >
                    <ChevronDownIcon className="size-4" />
                  </button>
                </DropdownMenuTrigger>
              </TooltipTrigger>
              <TooltipContent>Choose another shell</TooltipContent>
            </Tooltip>
            <DropdownMenuContent
              align="end"
              // Escape closes only the menu, not the tab behind it.
              onEscapeKeyDown={(event) => event.stopPropagation()}
              // Typing stays in the query field, however the menu closes.
              onCloseAutoFocus={(event) => {
                event.preventDefault();
                queryFieldRef.current?.focus();
              }}
            >
              {shellChoices.map((choice) => (
                <DropdownMenuItem
                  key={choice.id}
                  disabled={Boolean(choice.disabledReason)}
                  onSelect={() => {
                    if (choice.action.kind !== "command") return;
                    const command = choice.action.command;
                    if (command.kind !== "shell") return;
                    trackPick(command.isDefault ? "terminal" : choice.id);
                    onRunCommand(command);
                  }}
                >
                  {choice.label}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        ),
      };
    });
  const items = [
    ...visibleApps.filter((item) => item.group === "Apps"),
    ...visibleApps.filter((item) => item.group === "More"),
    ...recentItems,
  ];
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 p-3" data-testid="workspace-new-tab-page">
      {notice}
      <div className="flex min-h-0 flex-1 flex-col">
        <QuickPick<PageAction>
          label="Open an app in this tab"
          placeholder="Search apps and recent places…"
          segments={[
            {
              sourceId: "new-tab",
              ranking: "client",
              groupOrder: "match",
              fuzzyMatching: "words",
              items,
            },
          ]}
          query={page.query}
          onQueryChange={(query) => setPage({ query, activeId: null })}
          activeId={page.activeId}
          onActiveIdChange={(activeId) => setPage((current) => ({ ...current, activeId }))}
          emptyMessage="No app or recent place matches."
          matchHighlight="underline"
          autoFocus={autoFocus}
          fillHeight
          inputRef={queryFieldRef}
          onDismiss={onDismiss}
          onExpand={(item) => {
            if (!canChooseShell || item.id !== "terminal" || page.query.trim() !== "") return false;
            setShellMenuOpen(true);
            return true;
          }}
          onAccept={(item) => {
            trackPick(item.id);
            const action = item.value;
            if (action.kind === "recent") onOpenRecent?.(action.identity);
            else if (action.kind === "place") onOpenPlace(action.place);
            else if (action.kind === "text-search") onTextSearch();
            else onRunCommand(action.command);
          }}
        />
      </div>
    </div>
  );
}
