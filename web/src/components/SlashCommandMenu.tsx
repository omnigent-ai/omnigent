import { useCallback, useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { defaultRangeExtractor, useVirtualizer, type Range } from "@tanstack/react-virtual";
import {
  CircleAlertIcon,
  CircleXIcon,
  CommandIcon,
  LoaderCircleIcon,
  PlugIcon,
  TriangleAlertIcon,
  WandSparklesIcon,
} from "lucide-react";
import type { SkillsStatus } from "@/lib/types";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { ComposerFloatingTray } from "./ComposerFloatingTray";
import { MobileMenuGlassSurface } from "./MobileMenuGlassSurface";

/**
 * Built-in slash commands the web UI recognises directly. Each entry
 * maps a command name (lower-case, with leading slash) to a
 * human-readable description shown in the suggestions menu and
 * ``/help`` listing. The full set surfaced in the menu also
 * includes ``/skill-name`` entries derived from the session's
 * available skills (see ``buildSlashCommandMap`` in ChatPage). Lives
 * here (not ChatPage) so the menu can section rows into Commands vs
 * Skills without importing ChatPage — which imports NewChatDialog,
 * which imports this menu.
 */
export const BUILTIN_SLASH_COMMANDS: Record<string, string> = {
  "/compact": "Compact conversation context to free up space",
  "/clear": "Clear the context and continue in a new chat on the same machine",
  "/rewind": "Rewind the conversation to an earlier prompt and edit it",
  "/context": "Show context window usage for this session",
  "/effort": "Set reasoning effort: /effort low | medium | high | default",
  "/model": "Switch the model for this session: /model <name>",
  "/mcp": "Show MCP servers enabled for this session",
  "/permissions": "Change the approval mode for this session",
  "/goal": "View or set the goal for this session",
  "/loop": "Repeat a prompt: /loop <interval> <prompt> | /loop stop",
  "/new": "Start a blank session in the same project",
  "/btw": "Ask a side question — answered in a dismissable overlay, not saved to the conversation",
  "/side":
    "Start a side chat: an ephemeral fork opened as its own sub-agent chat, kept out of this conversation",
  "/help": "Show available slash commands",
};

// Built-ins the composer answers in the browser (a readout, picker or dialog), so typing one
// needn't wake an asleep sandbox. `false` marks those that reach the runner once given
// arguments (`/model <name>`, `/effort <level>`, `/goal <text>`).
const BROWSER_ONLY_SLASH_COMMANDS: Record<string, boolean> = {
  "/help": true,
  "/context": true,
  "/mcp": true,
  "/new": true,
  "/rewind": true,
  "/permissions": true,
  "/goal": false,
  "/model": false,
  "/effort": false,
};

const DEFAULT_BUILTIN_NAMES = new Set(Object.keys(BUILTIN_SLASH_COMMANDS));
const NO_SKILLS_WARNINGS: readonly string[] = [];
// First token must read as a command name (`/cross-review`,
// `/dev-productivity:simplify`) — letters/digits then word chars, `:`, `-`.
// The leading `/` is the only slash allowed IN THE NAME, so file paths like
// `/etc/hosts` don't match — but anything may follow the first whitespace,
// so args carrying paths or URLs (`/review-pr https://github.com/...`) do.
const SLASH_COMMAND_RE = /^\/[A-Za-z0-9][\w:-]*(\s|$)/;

/**
 * True when a user message reads as a slash-command invocation by shape: the
 * single guard shared by the composer's submit routing and highlight overlay.
 */
export function isSlashCommandText(text: string): boolean {
  return SLASH_COMMAND_RE.test(text.trim());
}

/**
 * The known command or skill `text` invokes, split from its arguments, or null.
 * Skill names may contain spaces, so the longest key in `commands` (prefix and
 * exact case included) that prefixes the text at a word boundary wins.
 */
export function matchSlashCommandInvocation(
  text: string,
  commands: Iterable<string>,
): { command: string; args: string } | null {
  const trimmed = text.trim();
  let command: string | null = null;
  for (const candidate of commands) {
    if (command !== null && candidate.length <= command.length) continue;
    if (!trimmed.startsWith(candidate)) continue;
    const rest = trimmed.slice(candidate.length);
    if (rest === "" || /^\s/.test(rest)) command = candidate;
  }
  if (command === null) return null;
  return { command, args: trimmed.slice(command.length).trim() };
}

/**
 * True when `text` invokes, or is still typing the name of, a browser-only built-in that
 * `builtins` offers. `commands` holds every invocable name, so a multi-word skill that starts
 * with a built-in's name still counts as the skill.
 */
export function slashCommandStaysInBrowser(
  text: string,
  commands: Iterable<string>,
  builtins: Record<string, string>,
): boolean {
  const trimmed = text.trim();
  // Sending lowercases the first word before matching a built-in, so `/Context` stays here too.
  const lowered = trimmed.replace(/^\S+/, (name) => name.toLowerCase());
  const offered = Object.keys(builtins).filter((name) => name in BROWSER_ONLY_SLASH_COMMANDS);
  // A partly typed name ("/conte") may still become one; a later edit decides.
  if (!/\s/.test(lowered) && offered.some((name) => name.startsWith(lowered))) return true;
  const match =
    matchSlashCommandInvocation(trimmed, commands) ?? matchSlashCommandInvocation(lowered, offered);
  if (match === null || !offered.includes(match.command)) return false;
  return BROWSER_ONLY_SLASH_COMMANDS[match.command] || match.args === "";
}

/**
 * True when `query` is a case-insensitive substring of the command name
 * (sans the leading `/`) or of the skill's display `label`. Never matches
 * the description, so a match is always explained by the row's name or
 * label. `name` is expected to carry the leading `/`.
 */
export function slashCommandMatches(name: string, query: string, label?: string): boolean {
  const q = query.toLowerCase();
  return name.slice(1).toLowerCase().includes(q) || Boolean(label?.toLowerCase().includes(q));
}

/**
 * Display names keyed by prefixed command, for skills whose label differs
 * from the command, e.g. `{"/asd-ste100": "Simplified Technical English"}`.
 */
export function skillDisplayNames(
  skills: readonly { name: string; display_name?: string | null }[],
  prefix: string,
): Record<string, string> {
  return Object.fromEntries(
    skills.flatMap((skill) => {
      const label = skill.display_name?.trim();
      return label && label !== skill.name ? [[`${prefix}${skill.name}`, label]] : [];
    }),
  );
}

/**
 * Inline menu text for a skill: its frontmatter display name, when that
 * differs from the typed command, ahead of the description. A skill in
 * `asd-ste100/` named "Simplified Technical English (ASD-STE100)" is typed
 * as `/asd-ste100` but labelled with its display name.
 */
export function skillMenuDescription(skill: {
  name: string;
  description: string;
  display_name?: string | null;
}): string {
  const label = skill.display_name?.trim();
  if (!label || label === skill.name) return skill.description;
  return skill.description ? `${label} — ${skill.description}` : label;
}

/**
 * Filter `commands` to those matching `query`, then rank them for display:
 * built-in commands before skills (so the "Commands" section stays above
 * "Skills" and the flat keyboard index walks the same order that's
 * rendered), and within each group, an exact name before name-prefix matches,
 * then mid-string matches, then matches on only the display `labels`. The sort is stable, so
 * commands that tie keep their insertion order. Returns the ranked,
 * slash-prefixed names.
 *
 * Prefix-priority matters because the first match is auto-highlighted and
 * Tab completes it and Enter can execute no-arg built-ins. Without
 * it a short query like `e` would highlight `/context` (it contains "e")
 * ahead of `/effort` (a prefix), so Enter could run an unrelated command
 * as a side effect. Shared by the menu render filter here and the two
 * composers' keyboard-nav filters (ChatPage `menuMatches`, NewChatDialog
 * `slashMenuMatches`) so the visible list and the keyboard index stay
 * aligned.
 */
export function rankedSlashCommandNames(
  commands: Record<string, string>,
  query: string,
  builtinNames: ReadonlySet<string> = DEFAULT_BUILTIN_NAMES,
  labels: Readonly<Record<string, string>> = {},
): string[] {
  const q = query.toLowerCase();
  // Built-ins first; within each group: exact name, prefix, substring, label-only.
  const rank = (name: string): number => {
    const group = builtinNames.has(name) ? 0 : 4;
    const body = name.slice(1).toLowerCase();
    return group + (body === q ? 0 : body.startsWith(q) ? 1 : body.includes(q) ? 2 : 3);
  };
  return Object.keys(commands)
    .filter((name) => slashCommandMatches(name, query, labels[name]))
    .sort((a, b) => rank(a) - rank(b));
}

/** Registry connection state for a `/mcp` row; host and custom rows have none. */
export type McpServerConnection = "connected" | "sign-in-required" | "unavailable";

/** The connection a session's running harness holds for a `/mcp` row. */
export interface McpLiveConnection {
  /**
   * `connected`, `failed`, `needs-auth`, `pending`, `disabled`, or `not-loaded` when the
   * harness's answer omits the server; others show as-is.
   */
  status: string;
  error?: string | null;
}

/** One row of the `/mcp` inventory. */
export interface McpServerRow {
  /** Unique among the rows when two share a name; defaults to `name`. */
  key?: string;
  name: string;
  description?: string | null;
  connection?: McpServerConnection;
  /** How a `sign-in-required` row signs in; absent rows offer no action. */
  signIn?: McpSignIn;
  /** What the session's harness reports right now; absent when it reports nothing. */
  live?: McpLiveConnection;
  /** The harness's name for this server, for Reconnect; set only with a reported `live`. */
  liveName?: string;
}

/**
 * Where a row's sign-in happens: in the panel (the registry popup), on a page the
 * host named, or in Settings when a token or workspace URL has to be typed.
 */
export type McpSignIn =
  { kind: "inline" } | { kind: "url"; url: string } | { kind: "settings"; href: string };

/** A sign-in that failed for one `/mcp` row. */
export interface McpSignInError {
  name: string;
  message: string;
}

/** An enable or disable in flight, or one that failed, keyed by `liveName`. */
export interface McpToggleTarget {
  name: string;
  enabled: boolean;
}

const MCP_CONNECTION_LABEL: Record<McpServerConnection, string> = {
  connected: "Connected",
  "sign-in-required": "Sign-in required",
  unavailable: "Not available to your account",
};

// Maps, because a harness status such as `constructor` must not match an object key.
const MCP_LIVE_LABEL = new Map<string, string>([
  ["connected", "Connected"],
  ["failed", "Failed"],
  ["needs-auth", "Needs sign-in"],
  ["pending", "Connecting…"],
  ["disabled", "Disabled"],
  // Enabled, with a connection state the harness doesn't report.
  ["enabled", "Enabled"],
  // The harness answered without this server: it is not loaded in the session.
  ["not-loaded", "Not loaded"],
]);

const MCP_LIVE_TONE = new Map<string, string>([
  ["failed", "text-destructive"],
  ["needs-auth", "text-amber-600 dark:text-amber-500"],
]);

/** Live states a Reconnect can change, as in Claude Code's own `/mcp`. */
const MCP_RECONNECTABLE = new Set(["failed", "needs-auth", "enabled"]);
/** Live states the harness can switch with Enable and Disable. */
const MCP_TOGGLEABLE = new Set(["enabled", "disabled"]);

function mcpLiveLabel(live: McpLiveConnection): string {
  const label = MCP_LIVE_LABEL.get(live.status) ?? live.status;
  return live.status === "failed" && live.error ? `${label}: ${live.error}` : label;
}

interface SlashCommandMenuProps {
  /** The text typed after the leading ``/``, used to filter suggestions. */
  query: string;
  /** Index of the currently highlighted suggestion (-1 = none). */
  activeIndex: number;
  /** Opens below the prompt's first line when the composer sits at the window top. */
  placement?: "above" | "below";
  /** Called when the user selects a command (click or keyboard). */
  onSelect: (cmd: string) => void;
  /**
   * Full command map to filter against — built-ins merged with the
   * session's available skills. Order is preserved by insertion and
   * drives the caller's keyboard navigation, so built-ins must come
   * first (skills after) for the section split below to stay aligned
   * with the flat match order.
   */
  commands: Record<string, string>;
  builtinNames?: ReadonlySet<string>;
  /** Skill display names by prefixed command; matched alongside the name. */
  labels?: Readonly<Record<string, string>>;
  /** Absent for menus without asynchronous skill discovery. */
  skillsStatus?: SkillsStatus | null;
  /** Sources discovery could not read, shown with the catalog they leave incomplete. */
  skillsWarnings?: readonly string[];
  /** Context-specific guidance when discovery cannot run yet. */
  skillsUnavailableMessage?: string;
  onRetrySkills?: () => void;
  /** Replace suggestions with the read-only MCP inventory for an exact `/mcp`. */
  showMcpServers?: boolean;
  /** Effective MCP servers: agent-declared plus host-native for the active harness. */
  mcpServers?: readonly McpServerRow[];
  mcpServersStatus?: string;
  mcpSettingsHref?: string;
  /** Start the in-place sign-in for a `sign-in-required` row, by row name. */
  onMcpSignIn?: (name: string) => void;
  /** Row whose sign-in popup is open, if any. */
  mcpAuthorizingName?: string | null;
  mcpSignInError?: McpSignInError | null;
  /** Reconnect a failed or needs-sign-in row in the session's harness, by its `liveName`. */
  onMcpReconnect?: (liveName: string) => void;
  /** `liveName` of the row reconnecting now, if any. */
  mcpReconnectingName?: string | null;
  /** A reconnect that failed, keyed by `liveName`. */
  mcpReconnectError?: McpSignInError | null;
  /** Enable or disable an `enabled` or `disabled` row in the session's harness. */
  onMcpSetEnabled?: (liveName: string, enabled: boolean) => void;
  mcpToggling?: McpToggleTarget | null;
  mcpToggleError?: (McpToggleTarget & { message: string }) | null;
}

function McpConnectionIcon({
  connection,
  live,
}: {
  connection?: McpServerConnection;
  live?: McpLiveConnection;
}) {
  if (live?.status === "failed")
    return <CircleXIcon aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-destructive" />;
  if (live?.status === "pending")
    return (
      <LoaderCircleIcon
        aria-hidden="true"
        className="mt-0.5 size-3.5 shrink-0 animate-spin text-muted-foreground"
      />
    );
  if (live?.status === "needs-auth" || connection === "sign-in-required")
    return (
      <TriangleAlertIcon aria-hidden="true" className="mt-0.5 size-3.5 shrink-0 text-amber-500" />
    );
  if (connection === "unavailable")
    return (
      <CircleAlertIcon
        aria-hidden="true"
        className="mt-0.5 size-3.5 shrink-0 text-muted-foreground"
      />
    );
  const connected = live ? live.status === "connected" : connection === "connected";
  return (
    <PlugIcon
      aria-hidden="true"
      className={cn(
        "mt-0.5 size-3.5 shrink-0",
        connected ? "text-emerald-500" : "text-muted-foreground",
      )}
    />
  );
}

function McpReconnectAction({
  server,
  reconnecting,
  disabled,
  onReconnect,
}: {
  server: McpServerRow;
  reconnecting: boolean;
  /** Any row is reconnecting: the harness handles one control request at a time. */
  disabled: boolean;
  onReconnect: (liveName: string) => void;
}) {
  const liveName = server.liveName;
  if (liveName === undefined) return null;
  return (
    <button
      type="button"
      data-testid={`mcp-reconnect-${server.name}`}
      disabled={disabled}
      className="flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-0.5 text-xs text-foreground hover:bg-muted disabled:opacity-60 dark:hover:bg-muted/50"
      onClick={() => onReconnect(liveName)}
    >
      {reconnecting && <LoaderCircleIcon aria-hidden="true" className="size-3 animate-spin" />}
      {reconnecting ? "Reconnecting…" : "Reconnect"}
    </button>
  );
}

const MCP_DISABLE_LABELS = { idle: "Disable", pending: "Disabling…" };
const MCP_ENABLE_LABELS = { idle: "Enable", pending: "Enabling…" };

function McpToggleAction({
  liveName,
  name,
  enabled,
  toggling,
  disabled,
  onSetEnabled,
}: {
  liveName: string;
  name: string;
  /** The row's current state; the button offers the other one. */
  enabled: boolean;
  toggling: boolean;
  disabled: boolean;
  onSetEnabled: (liveName: string, enabled: boolean) => void;
}) {
  const labels = enabled ? MCP_DISABLE_LABELS : MCP_ENABLE_LABELS;
  const label = toggling ? labels.pending : labels.idle;
  return (
    <button
      type="button"
      data-testid={`mcp-toggle-${name}`}
      disabled={disabled}
      className="flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-0.5 text-xs text-foreground hover:bg-muted disabled:opacity-60 dark:hover:bg-muted/50"
      onClick={() => onSetEnabled(liveName, !enabled)}
    >
      {toggling && <LoaderCircleIcon aria-hidden="true" className="size-3 animate-spin" />}
      {label}
    </button>
  );
}

function McpSignInAction({
  server,
  signingIn,
  disabled,
  onSignIn,
}: {
  server: McpServerRow;
  /** This row's sign-in is the one running. */
  signingIn: boolean;
  /** Any row's sign-in is running: a second popup would silently cancel the first. */
  disabled: boolean;
  onSignIn?: (name: string) => void;
}) {
  const signIn = server.signIn;
  if (signIn === undefined) return null;
  if (signIn.kind === "url")
    return (
      <a
        href={signIn.url}
        target="_blank"
        rel="noopener noreferrer"
        data-testid={`mcp-sign-in-url-${server.name}`}
        className="flex shrink-0 items-center rounded-md border border-border px-2 py-0.5 text-xs text-foreground hover:bg-muted dark:hover:bg-muted/50"
      >
        Sign in
      </a>
    );
  if (signIn.kind === "settings")
    return (
      <Link
        className="shrink-0 text-xs underline hover:text-foreground"
        to={signIn.href}
        data-testid={`mcp-sign-in-link-${server.name}`}
      >
        Sign in from Settings
      </Link>
    );
  if (!onSignIn) return null;
  return (
    <button
      type="button"
      data-testid={`mcp-sign-in-${server.name}`}
      disabled={disabled}
      className="flex shrink-0 items-center gap-1 rounded-md border border-border px-2 py-0.5 text-xs text-foreground hover:bg-muted disabled:opacity-60 dark:hover:bg-muted/50"
      onClick={() => onSignIn(server.name)}
    >
      {signingIn && <LoaderCircleIcon aria-hidden="true" className="size-3 animate-spin" />}
      {signingIn ? "Signing in…" : "Sign in"}
    </button>
  );
}

interface McpServerRowsProps {
  servers?: readonly McpServerRow[];
  status?: string;
  onSignIn?: (name: string) => void;
  authorizingName?: string | null;
  signInError?: McpSignInError | null;
  onReconnect?: (liveName: string) => void;
  reconnectingName?: string | null;
  reconnectError?: McpSignInError | null;
  onSetEnabled?: (liveName: string, enabled: boolean) => void;
  toggling?: McpToggleTarget | null;
  toggleError?: (McpToggleTarget & { message: string }) | null;
}

function McpServerRows({
  servers,
  status,
  onSignIn,
  authorizingName,
  signInError,
  onReconnect,
  reconnectingName,
  reconnectError,
  onSetEnabled,
  toggling,
  toggleError,
}: McpServerRowsProps) {
  // The harness takes one control command at a time.
  const actionPending = Boolean(reconnectingName) || Boolean(toggling);
  // With live status unavailable no row carries the harness's name, so the
  // refusal shows for the panel rather than being lost.
  const unmatched = <Failure extends { name: string }>(failure: Failure | null | undefined) =>
    failure && !servers?.some((server) => server.liveName === failure.name) ? failure : null;
  const unmatchedReconnectError = unmatched(reconnectError);
  const unmatchedToggleError = unmatched(toggleError);
  if (!servers?.length && !status && !unmatchedReconnectError && !unmatchedToggleError) {
    return (
      <div role="status" className="px-2 py-2 text-ui text-muted-foreground">
        No MCP servers enabled for this session.
      </div>
    );
  }
  return (
    <>
      {servers?.map((server) => {
        const needsSignIn = server.connection === "sign-in-required";
        const live = server.live;
        const liveTrouble = live !== undefined && MCP_RECONNECTABLE.has(live.status);
        const rowReconnectError =
          // Once the row recovers, an old failure no longer describes it.
          liveTrouble && reconnectError && reconnectError.name === server.liveName
            ? reconnectError
            : null;
        const toggleable =
          onSetEnabled !== undefined &&
          server.liveName !== undefined &&
          live !== undefined &&
          MCP_TOGGLEABLE.has(live.status);
        // A change that applied late leaves the row as asked, so its failure is stale.
        const rowToggleError =
          toggleError &&
          toggleError.name === server.liveName &&
          (live?.status === "enabled") !== toggleError.enabled
            ? toggleError
            : null;
        return (
          <div
            key={server.key ?? server.name}
            data-testid={`mcp-server-row-${server.name}`}
            className="rounded-md px-2 py-1.5"
          >
            <div className="flex items-start gap-2">
              <McpConnectionIcon connection={server.connection} live={live} />
              <div className="min-w-0 flex-1">
                <div className="text-ui text-foreground">{server.name}</div>
                {server.description && (
                  <div className="truncate text-xs leading-4 text-muted-foreground">
                    {server.description}
                  </div>
                )}
                {server.connection && (
                  <div
                    className={cn(
                      "text-xs leading-4",
                      needsSignIn ? "text-amber-600 dark:text-amber-500" : "text-muted-foreground",
                    )}
                  >
                    {live ? "Account: " : ""}
                    {MCP_CONNECTION_LABEL[server.connection]}
                  </div>
                )}
                {live && (
                  <div
                    data-testid={`mcp-live-status-${server.name}`}
                    className={cn(
                      "break-words text-xs leading-4",
                      MCP_LIVE_TONE.get(live.status) ?? "text-muted-foreground",
                    )}
                  >
                    In this session: {mcpLiveLabel(live)}
                  </div>
                )}
              </div>
              {needsSignIn && (
                <McpSignInAction
                  server={server}
                  signingIn={authorizingName === server.name}
                  disabled={authorizingName != null}
                  onSignIn={onSignIn}
                />
              )}
              {/* Signing in comes first; the row offers Reconnect once the account is connected. */}
              {liveTrouble && !needsSignIn && onReconnect && (
                <McpReconnectAction
                  server={server}
                  reconnecting={Boolean(reconnectingName) && reconnectingName === server.liveName}
                  disabled={actionPending}
                  onReconnect={onReconnect}
                />
              )}
              {toggleable && (
                <McpToggleAction
                  liveName={server.liveName!}
                  name={server.name}
                  enabled={live!.status === "enabled"}
                  toggling={toggling?.name === server.liveName}
                  disabled={actionPending}
                  onSetEnabled={onSetEnabled!}
                />
              )}
            </div>
            {signInError?.name === server.name && (
              <div role="alert" className="mt-1 pl-5 text-xs leading-4 text-destructive">
                {signInError.message}
              </div>
            )}
            {rowReconnectError && (
              <div role="alert" className="mt-1 pl-5 text-xs leading-4 text-destructive">
                Reconnect failed: {rowReconnectError.message}
              </div>
            )}
            {rowToggleError && (
              <div role="alert" className="mt-1 pl-5 text-xs leading-4 text-destructive">
                {rowToggleError.enabled ? "Enable" : "Disable"} failed: {rowToggleError.message}
              </div>
            )}
          </div>
        );
      })}
      {unmatchedReconnectError && (
        <div
          role="alert"
          data-testid="mcp-reconnect-error"
          className="break-words px-2 py-1 text-xs leading-4 text-destructive"
        >
          Reconnecting {unmatchedReconnectError.name} failed: {unmatchedReconnectError.message}
        </div>
      )}
      {unmatchedToggleError && (
        <div
          role="alert"
          data-testid="mcp-toggle-error"
          className="break-words px-2 py-1 text-xs leading-4 text-destructive"
        >
          {unmatchedToggleError.enabled ? "Enabling" : "Disabling"} {unmatchedToggleError.name}{" "}
          failed: {unmatchedToggleError.message}
        </div>
      )}
      {status && (
        <div role="status" className="px-2 py-2 text-ui text-muted-foreground">
          {status}
        </div>
      )}
    </>
  );
}

function McpServerMenu({
  settingsHref = "/settings/harnesses",
  ...rowProps
}: McpServerRowsProps & { settingsHref?: string }) {
  return (
    <div
      data-testid="mcp-server-menu"
      onMouseDown={(event) => event.preventDefault()}
      className="menu-surface mobile-menu-glass absolute bottom-full left-0 z-30 mb-2 w-[28rem] max-w-[calc(100vw-24px)] overflow-hidden rounded-[16px] border border-border bg-popover p-2 shadow-menu"
    >
      <MobileMenuGlassSurface />
      <div className="px-2 py-1">
        <div className="font-medium text-ui text-foreground">MCP servers</div>
        <div className="text-xs leading-4 text-muted-foreground">Enabled for this session</div>
      </div>
      <div className="max-h-64 overflow-y-auto">
        <McpServerRows {...rowProps} />
      </div>
      <div className="mt-1 border-border border-t px-2 pt-2 text-xs text-muted-foreground">
        <Link className="underline hover:text-foreground" to={settingsHref}>
          Go to Settings
        </Link>{" "}
        to configure MCP servers.
      </div>
    </div>
  );
}

/** One filtered menu row, carrying its index in the flat match order. */
interface MenuRow {
  /** Slash-prefixed command name, e.g. ``"/review-pr"``. */
  name: string;
  /** One-line description shown beside the name; a cut-off one also opens in a tooltip. */
  description: string;
  /** Index into the flat ``matches`` list — the caller's keyboard index. */
  flatIndex: number;
  isBuiltin: boolean;
}

/** One line of the menu's scrolling list: a section header, a status notice, or a row. */
type MenuEntry =
  | { kind: "header"; key: string; label: string }
  | { kind: "status"; key: string; content: ReactNode }
  | { kind: "row"; key: string; row: MenuRow };

// Starting guesses before an entry is measured, close to their rendered heights.
const ENTRY_HEIGHT_ESTIMATE = { header: 24, status: 28, row: 30 } as const;
const MENU_OVERSCAN = 8;

function RetrySkillsButton({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      className="underline hover:text-foreground"
      onMouseDown={(e) => e.preventDefault()}
      onClick={onClick}
    >
      Retry
    </button>
  );
}

/** How long the pointer or keyboard highlight rests on a cut-off row before its tooltip opens. */
const DESCRIPTION_TOOLTIP_DELAY_MS = 400;

function isCutOff(element: HTMLElement | null): boolean {
  return element !== null && element.scrollWidth > element.clientWidth;
}

/** A row inside a section list ("Commands" or "Skills"). */
function MenuRowButton({
  row,
  active,
  activeIndex,
  tooltipOpen,
  onTooltipOpenChange,
  onSelect,
}: {
  /** The row to render. */
  row: MenuRow;
  /** Whether this row is the keyboard-highlighted one. */
  active: boolean;
  /** The menu's highlighted index; moving it closes this row's tooltip. */
  activeIndex: number;
  /** Whether this row's description tooltip is the menu's open one. */
  tooltipOpen: boolean;
  /** Opens or closes this row's tooltip, called with the row's name. */
  onTooltipOpenChange: (name: string, open: boolean) => void;
  /** Selection callback, called with the slash-prefixed name. */
  onSelect: (cmd: string) => void;
}) {
  const { name, isBuiltin } = row;
  const descriptionRef = useRef<HTMLSpanElement>(null);
  const hoverTimerRef = useRef<number | undefined>(undefined);
  const mobileViewport = useIsMobileViewport();
  // A highlight resting on a cut-off row opens its tooltip, except in the mobile layout where most
  // rows are cut off; a highlight move or new description closes it and drops a pending hover.
  useEffect(() => {
    const timer =
      active && !mobileViewport
        ? window.setTimeout(
            () => onTooltipOpenChange(name, isCutOff(descriptionRef.current)),
            DESCRIPTION_TOOLTIP_DELAY_MS,
          )
        : undefined;
    return () => {
      window.clearTimeout(timer);
      window.clearTimeout(hoverTimerRef.current);
      hoverTimerRef.current = undefined;
      onTooltipOpenChange(name, false);
    };
  }, [active, activeIndex, mobileViewport, name, onTooltipOpenChange, row.description]);
  const tooltipRef = useRef<HTMLDivElement>(null);
  // The composer keeps focus, so PageUp/PageDown page through a description taller than the cap.
  useEffect(() => {
    if (!tooltipOpen) return;
    function pageDescription(event: KeyboardEvent) {
      const tooltip = tooltipRef.current;
      const direction = event.key === "PageDown" ? 1 : event.key === "PageUp" ? -1 : 0;
      if (!tooltip || direction === 0 || event.defaultPrevented) return;
      if (event.shiftKey || event.metaKey || event.ctrlKey || event.altKey) return;
      if (tooltip.scrollHeight <= tooltip.clientHeight) return;
      event.preventDefault();
      // Stepping two lines short of the box keeps the line cut at its edge in view.
      const lineHeight = parseFloat(getComputedStyle(tooltip).lineHeight);
      tooltip.scrollBy({ top: direction * (tooltip.clientHeight - 2 * lineHeight) });
    }
    document.addEventListener("keydown", pageDescription);
    return () => document.removeEventListener("keydown", pageDescription);
  }, [tooltipOpen]);
  // Wand in pink for skills (per design feedback — distinct from the
  // info-blue slash-command tint, and from plain Sparkles which marks
  // thinking/reasoning blocks), the ⌘ glyph in slate for built-ins.
  const Icon = isBuiltin ? CommandIcon : WandSparklesIcon;
  return (
    <Tooltip
      open={tooltipOpen}
      onOpenChange={(open) => onTooltipOpenChange(name, open && isCutOff(descriptionRef.current))}
    >
      <TooltipTrigger asChild>
        <button
          type="button"
          data-testid={`slash-menu-item-${row.name.slice(1)}`}
          data-active={active ? "true" : undefined}
          className={cn(
            "flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-ui text-foreground hover:bg-muted dark:hover:bg-muted/50",
            active && "bg-muted dark:bg-muted/50",
          )}
          // The menu times hovers itself, since a highlight move can't cancel Radix's timer.
          onPointerMove={(e) => {
            e.preventDefault();
            if (e.pointerType === "touch" || tooltipOpen || hoverTimerRef.current !== undefined) {
              return;
            }
            hoverTimerRef.current = window.setTimeout(() => {
              hoverTimerRef.current = undefined;
              if (isCutOff(descriptionRef.current)) onTooltipOpenChange(name, true);
            }, DESCRIPTION_TOOLTIP_DELAY_MS);
          }}
          onPointerLeave={() => {
            window.clearTimeout(hoverTimerRef.current);
            hoverTimerRef.current = undefined;
          }}
          // preventDefault keeps the textarea focused while the user clicks.
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => onSelect(row.name)}
        >
          <span className="flex size-4 shrink-0 items-center justify-center">
            <Icon
              className={cn(
                "size-3.5",
                isBuiltin
                  ? "text-slate-500 dark:text-slate-400"
                  : "text-pink-500 dark:text-pink-400",
              )}
            />
          </span>
          <span className="shrink-0">{row.name}</span>
          {/* Description inline (matching the "+" tray), so the menu is
              self-describing without a separate detail card. */}
          {row.description && (
            <span
              ref={descriptionRef}
              data-testid={`slash-menu-description-${row.name.slice(1)}`}
              className="truncate text-xs leading-4 text-muted-foreground"
            >
              {row.description}
            </span>
          )}
        </button>
      </TooltipTrigger>
      {row.description && (
        <TooltipContent
          ref={tooltipRef}
          side="top"
          align="end"
          data-testid={`slash-menu-tooltip-${row.name.slice(1)}`}
          // Top-aligned so a description taller than the cap scrolls from its first line.
          className="max-h-64 max-w-[min(28rem,calc(100vw-2rem))] items-start overflow-y-auto break-words text-xs leading-4"
          // Pressing inside the tooltip keeps the textarea focused, so the menu stays open.
          onMouseDown={(e) => e.preventDefault()}
        >
          {row.description}
        </TooltipContent>
      )}
    </Tooltip>
  );
}

/**
 * Floating suggestions menu rendered above the composer when the user
 * starts a slash command, shared by the in-session composer (ChatPage)
 * and the new-chat landing composer (NewChatDialog). Cursor-style
 * layout: a panel with "Commands" / "Skills" section headers and icon +
 * name + one-line description rows. Resting the pointer or keyboard
 * highlight on a cut-off row shows its full description in a tooltip.
 * Only commands whose name (sans ``/``) contains the current query as a
 * case-insensitive substring are shown.
 * Positioned via ``absolute bottom-full`` relative to the rounded
 * composer container, or below its first line when ``placement`` is
 * ``below``. Exported for direct unit testing.
 */
export function SlashCommandMenu({
  query,
  activeIndex,
  placement = "above",
  onSelect,
  commands,
  builtinNames = DEFAULT_BUILTIN_NAMES,
  labels,
  skillsStatus,
  skillsWarnings = NO_SKILLS_WARNINGS,
  skillsUnavailableMessage = "Skills unavailable while disconnected.",
  onRetrySkills,
  showMcpServers = false,
  mcpServers,
  mcpServersStatus,
  mcpSettingsHref,
  onMcpSignIn,
  mcpAuthorizingName,
  mcpSignInError,
  onMcpReconnect,
  mcpReconnectingName,
  mcpReconnectError,
  onMcpSetEnabled,
  mcpToggling,
  mcpToggleError,
}: SlashCommandMenuProps) {
  const matchedNames = rankedSlashCommandNames(commands, query, builtinNames, labels);
  const listRef = useRef<HTMLDivElement>(null);
  // One description tooltip at a time, so a hover never leaves one beside the highlighted row's.
  const [tooltipRow, setTooltipRow] = useState<string | null>(null);
  const setRowTooltipOpen = useCallback((name: string, open: boolean) => {
    setTooltipRow((current) => (open ? name : current === name ? null : current));
  }, []);
  // Keep the keyboard-highlighted row visible as the user arrows past the
  // visible window of this capped-height, scrollable list. Without this the
  // selection silently moves off-screen. Mirrors the WorkspacePathField
  // dropdown pattern (``data-active`` + ``scrollIntoView({ block: "nearest" })``).
  useEffect(() => {
    if (activeIndex < 0 || !listRef.current) return;
    listRef.current.querySelector('[data-active="true"]')?.scrollIntoView({ block: "nearest" });
  }, [activeIndex]);
  if (showMcpServers)
    return (
      <McpServerMenu
        servers={mcpServers}
        status={mcpServersStatus}
        settingsHref={mcpSettingsHref}
        onSignIn={onMcpSignIn}
        authorizingName={mcpAuthorizingName}
        signInError={mcpSignInError}
        onReconnect={onMcpReconnect}
        reconnectingName={mcpReconnectingName}
        reconnectError={mcpReconnectError}
        onSetEnabled={onMcpSetEnabled}
        toggling={mcpToggling}
        toggleError={mcpToggleError}
      />
    );
  if (matchedNames.length === 0 && skillsStatus == null) return null;

  // The flat match order (from rankedSlashCommandNames) drives the caller's
  // keyboard index. It ranks built-ins before skills, so the partition below
  // stays contiguous and rendering Commands above Skills preserves the
  // visual = keyboard order.
  const rows: MenuRow[] = matchedNames.map((name, flatIndex) => ({
    name,
    description: commands[name] ?? "",
    flatIndex,
    isBuiltin: builtinNames.has(name),
  }));
  const builtinRows = rows.filter((r) => r.isBuiltin);
  const skillRows = rows.filter((r) => !r.isBuiltin);

  // The flat list the virtualizer windows. Built-in rows come first, so the visual order matches
  // the keyboard order.
  const entries: MenuEntry[] = [];
  if (builtinRows.length > 0)
    entries.push({ kind: "header", key: "header:commands", label: "Commands" });
  for (const row of builtinRows) entries.push({ kind: "row", key: `row:${row.name}`, row });
  if (skillRows.length > 0 || skillsStatus != null)
    entries.push({ kind: "header", key: "header:skills", label: "Skills" });
  if (skillsStatus === "loading")
    entries.push({
      kind: "status",
      key: "status:loading",
      content: (
        <div
          role="status"
          className="flex items-center gap-2 px-1.5 py-1 text-ui text-muted-foreground"
        >
          <LoaderCircleIcon aria-hidden="true" className="size-3.5 shrink-0 animate-spin" />
          Loading skills…
        </div>
      ),
    });
  if (skillsStatus === "error")
    entries.push({
      kind: "status",
      key: "status:error",
      content: (
        <div role="status" className="px-1.5 py-1 text-ui text-muted-foreground">
          Couldn’t load skills. {onRetrySkills && <RetrySkillsButton onClick={onRetrySkills} />}
        </div>
      ),
    });
  if (skillsStatus === "unavailable")
    entries.push({
      kind: "status",
      key: "status:unavailable",
      content: (
        <div role="status" className="px-1.5 py-1 text-ui text-muted-foreground">
          {skillsUnavailableMessage}
        </div>
      ),
    });
  // An incomplete catalog explains itself; "No skills available" is only claimed when complete.
  if (skillsStatus === "ready" && skillsWarnings.length > 0)
    entries.push({
      kind: "status",
      key: "status:warnings",
      content: (
        <div role="status" className="px-1.5 py-1 text-ui text-muted-foreground">
          {skillsWarnings.map((warning) => (
            <span key={warning} className="block break-words">
              {warning}
            </span>
          ))}
          {onRetrySkills && <RetrySkillsButton onClick={onRetrySkills} />}
        </div>
      ),
    });
  if (
    skillsStatus === "ready" &&
    skillRows.length === 0 &&
    (query !== "" || skillsWarnings.length === 0)
  )
    entries.push({
      kind: "status",
      key: "status:empty",
      content: (
        <div role="status" className="px-1.5 py-1 text-ui text-muted-foreground">
          {query ? "No matching skills" : "No skills available"}
        </div>
      ),
    });
  for (const row of skillRows) entries.push({ kind: "row", key: `row:${row.name}`, row });

  return (
    <TooltipProvider>
      <ComposerFloatingTray
        data-testid="slash-command-menu"
        className={
          placement === "above"
            ? "bottom-full mb-2 overflow-hidden"
            : "top-11 flex max-h-[calc(100%-2.75rem)] flex-col overflow-hidden"
        }
      >
        <VirtualMenuEntries
          entries={entries}
          listRef={listRef}
          activeIndex={activeIndex}
          renderRow={(row) => (
            <MenuRowButton
              row={row}
              active={row.flatIndex === activeIndex}
              activeIndex={activeIndex}
              tooltipOpen={tooltipRow === row.name}
              onTooltipOpenChange={setRowTooltipOpen}
              onSelect={onSelect}
            />
          )}
        />
      </ComposerFloatingTray>
    </TooltipProvider>
  );
}

/**
 * Mounts only the entries in and near the menu's scrolled window. A catalog of
 * hundreds of skills otherwise mounts a row and tooltip per skill, and opening
 * the menu or typing a character re-lays them all out. The highlighted row
 * stays mounted wherever it is, so the menu's `scrollIntoView` can reach it
 * and its tooltip has an anchor.
 */
function VirtualMenuEntries({
  entries,
  listRef,
  activeIndex,
  renderRow,
}: {
  entries: MenuEntry[];
  listRef: RefObject<HTMLDivElement | null>;
  activeIndex: number;
  renderRow: (row: MenuRow) => ReactNode;
}) {
  const activeEntry = entries.findIndex(
    (entry) => entry.kind === "row" && entry.row.flatIndex === activeIndex,
  );
  const virtualizer = useVirtualizer({
    count: entries.length,
    getScrollElement: () => listRef.current,
    estimateSize: (index) => ENTRY_HEIGHT_ESTIMATE[entries[index]?.kind ?? "row"],
    overscan: MENU_OVERSCAN,
    getItemKey: (index) => entries[index]?.key ?? index,
    rangeExtractor: useCallback(
      (range: Range) => {
        const indexes = defaultRangeExtractor(range);
        if (activeEntry >= 0 && !indexes.includes(activeEntry)) {
          indexes.push(activeEntry);
          indexes.sort((a, b) => a - b);
        }
        return indexes;
      },
      [activeEntry],
    ),
  });
  // The scroller lives here, not in the menu: a parent's ref attaches after this component's
  // layout effects, so the virtualizer would mount with no scroll element and no rows.
  return (
    // The list is the only scroller, also when the menu is capped below the prompt.
    <div ref={listRef} className="max-h-[22rem] min-h-0 overflow-y-auto">
      <div className="relative w-full" style={{ height: virtualizer.getTotalSize() }}>
        {virtualizer.getVirtualItems().map((item) => {
          const entry = entries[item.index];
          if (!entry) return null;
          return (
            <div
              key={item.key}
              data-index={item.index}
              ref={virtualizer.measureElement}
              className="absolute top-0 right-0 left-0"
              style={{ transform: `translateY(${item.start}px)` }}
            >
              {entry.kind === "header" ? (
                <div className="px-2 py-1 text-xs leading-4 text-muted-foreground">
                  {entry.label}
                </div>
              ) : entry.kind === "status" ? (
                entry.content
              ) : (
                renderRow(entry.row)
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
